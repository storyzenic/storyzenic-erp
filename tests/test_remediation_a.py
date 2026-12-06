"""Remediation tests for audit area A (authentication, sessions, headers, crypto, RBAC, settings)."""
from __future__ import annotations

import re
import time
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


def _now() -> int:
    return int(datetime.now(timezone.utc).timestamp())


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


def _clear_attempts(app):
    _exec(app, "DELETE FROM login_attempts")


@pytest.fixture(autouse=True)
def _clean_state(app):
    _clear_attempts(app)
    yield
    _clear_attempts(app)
    app.config["DISABLE_IP_RATE_LIMIT"] = True
    app.config.pop("REQUIRE_MFA_DESIGNATIONS", None)
    _exec(app, "UPDATE users SET totp_enabled = FALSE, totp_secret_encrypted = '', totp_pending_secret_encrypted = '', totp_last_used_step = 0 WHERE totp_enabled OR totp_secret_encrypted <> ''")
    _exec(app, "DELETE FROM mfa_recovery_codes")


def _post_login(client, email, password, ip="10.20.0.1", follow=False):
    page = client.get("/login", environ_base={"REMOTE_ADDR": ip})
    csrf = get_csrf_from_html(page.get_data(as_text=True))
    return client.post(
        "/login",
        environ_base={"REMOTE_ADDR": ip},
        data={"email": email, "password": password, "csrf_token": csrf},
        follow_redirects=follow,
    )


def _enroll_mfa(client, csrf, password):
    r = client.post("/api/auth/mfa/setup", headers={"X-CSRF-Token": csrf}, json={"current_password": password})
    assert r.status_code == 200, r.get_json()
    secret = r.get_json()["secret"]
    r2 = client.post("/api/auth/mfa/enable", headers={"X-CSRF-Token": csrf}, json={"code": totp_code(secret, for_time=_now() - 30)})
    assert r2.status_code == 200, r2.get_json()
    return secret, r2.get_json()["recovery_codes"]


def _csrf_for(client):
    return get_csrf_from_html(client.get("/").get_data(as_text=True))


# ---------------------------------------------------------------- A-01 / A-06


def test_a01_blocked_attempts_skip_scrypt_and_do_not_flood_audit(app, client, monkeypatch):
    import app.auth as auth_mod

    app.config["DISABLE_IP_RATE_LIMIT"] = False
    calls = []
    orig = auth_mod.verify_password
    monkeypatch.setattr(auth_mod, "verify_password", lambda h, p: calls.append(1) or orig(h, p))
    email = "owner@storyzenic.com"
    for _ in range(5):
        assert _post_login(client, email, "wrong-guess-1", ip="10.30.0.1").status_code == 401
    assert len(calls) == 5
    audit_before = _one(app, "SELECT COUNT(*) AS c FROM audit_log WHERE action = 'login_blocked_throttle'")["c"]
    for _ in range(8):
        assert _post_login(client, email, "StoryZenic!2026", ip="10.30.0.1").status_code == 401
    assert len(calls) == 5, "blocked attempts must not run scrypt"
    audit_after = _one(app, "SELECT COUNT(*) AS c FROM audit_log WHERE action = 'login_blocked_throttle'")["c"]
    assert audit_after - audit_before <= 1


def test_a01_ip_ceiling_counts_blocked_requests_and_long_email_rejected(app, client, monkeypatch):
    import app.auth as auth_mod

    app.config["DISABLE_IP_RATE_LIMIT"] = False
    calls = []
    orig = auth_mod.verify_password
    monkeypatch.setattr(auth_mod, "verify_password", lambda h, p: calls.append(1) or orig(h, p))
    for i in range(auth_mod.IP_MAX_ATTEMPTS + 6):
        _post_login(client, f"user{i}@example.com", "x", ip="10.31.0.1")
    assert len(calls) == auth_mod.IP_MAX_ATTEMPTS
    rows = _one(app, "SELECT COUNT(*) AS c FROM login_attempts WHERE ip = '10.31.0.1'")["c"]
    assert rows == auth_mod.IP_MAX_ATTEMPTS  # R-A-06: blocked requests are not recorded, so polling cannot keep an IP blocked

    calls.clear()
    long_email = "a" * 300 + "@example.com"
    before = _one(app, "SELECT COUNT(*) AS c FROM audit_log")["c"]
    assert _post_login(client, long_email, "x", ip="10.31.0.2").status_code == 401
    assert calls == []
    assert _one(app, "SELECT COUNT(*) AS c FROM audit_log")["c"] == before


def test_a06_account_throttle_does_not_lock_out_trusted_device(app, client):
    app.config["DISABLE_IP_RATE_LIMIT"] = False
    email = "owner@storyzenic.com"
    login_as(client, *OWNER)
    assert client.get_cookie("sz_trusted") is not None
    client.get("/logout")
    with app.app_context():
        with db_cursor(commit=True) as cur:
            for _ in range(15):
                cur.execute("INSERT INTO login_attempts (ip) VALUES (%s)", (f"acct|{email}",))
    r_trusted = _post_login(client, *OWNER, ip="10.32.0.9")
    assert r_trusted.status_code == 302 and r_trusted.headers["Location"].endswith("/")
    note = _one(app, "SELECT id FROM notifications WHERE title = 'Sign-in attempts throttled' LIMIT 1")
    assert note is None  # trusted login never triggers the alert

    attacker = app.test_client()
    r_attacker = _post_login(attacker, *OWNER, ip="10.32.0.10")
    assert r_attacker.status_code == 401
    note = _one(app, "SELECT id FROM notifications WHERE title = 'Sign-in attempts throttled' ORDER BY id DESC LIMIT 1")
    assert note is not None


# ---------------------------------------------------------------- A-02


def test_a02_logout_revokes_copied_cookie(app):
    c1 = app.test_client()
    login_as(c1, *OWNER)
    cookie = c1.get_cookie("session").value
    assert c1.get("/api/nav").status_code == 200

    thief = app.test_client()
    thief.set_cookie("session", cookie)
    assert thief.get("/api/nav").status_code == 200

    c1.post("/logout", headers={"X-CSRF-Token": _csrf_for(c1)})
    assert thief.get("/api/nav").status_code == 401


def test_a02_idle_and_absolute_expiry_enforced(app):
    c = app.test_client()
    login_as(c, *OWNER)
    uid = _one(app, "SELECT id FROM users WHERE email = %s", (OWNER[0],))["id"]
    assert c.get("/api/nav").status_code == 200
    _exec(app, "UPDATE auth_sessions SET last_seen_at = NOW() - INTERVAL '3 hours' WHERE user_id = %s AND revoked_at IS NULL", (uid,))
    assert c.get("/api/nav").status_code == 401

    c2 = app.test_client()
    login_as(c2, *OWNER)
    _exec(app, "UPDATE auth_sessions SET created_at = NOW() - INTERVAL '13 hours' WHERE user_id = %s AND revoked_at IS NULL", (uid,))
    assert c2.get("/api/nav").status_code == 401


def test_a02_cookie_without_session_registry_or_version_is_rejected(app, client):
    uid = _one(app, "SELECT id FROM users WHERE email = %s", (OWNER[0],))["id"]
    with client.session_transaction() as sess:
        sess["user_id"] = uid
        sess["csrf_token"] = "x"
    assert client.get("/api/nav").status_code == 401
    with client.session_transaction() as sess:
        sess["user_id"] = uid
        sess["session_version"] = 1
    assert client.get("/api/nav").status_code == 401


def test_a02_mfa_enrolment_revokes_other_sessions(app):
    attacker = app.test_client()
    login_as(attacker, *PM)
    victim = app.test_client()
    csrf = login_as(victim, *PM)
    assert attacker.get("/api/nav").status_code == 200
    _enroll_mfa(victim, csrf, PM[1])
    assert victim.get("/api/nav").status_code == 200
    assert attacker.get("/api/nav").status_code == 401


# ---------------------------------------------------------------- A-05


def test_a05_mfa_enforced_for_configured_designations_and_recovery_codes(app):
    app.config["REQUIRE_MFA_DESIGNATIONS"] = ["pm"]
    c = app.test_client()
    r = _post_login(c, *PM)
    assert r.status_code == 302
    r = c.get("/clients")
    assert r.status_code == 302 and "/mfa-enroll" in r.headers["Location"]
    r_api = c.get("/api/notifications")
    assert r_api.status_code == 403 and r_api.get_json()["mfa_enrollment_required"] is True
    assert c.get("/mfa-enroll").status_code == 200
    csrf = get_csrf_from_html(c.get("/mfa-enroll").get_data(as_text=True))
    _secret, codes = _enroll_mfa(c, csrf, PM[1])
    assert len(codes) == 10 and all(re.fullmatch(r"[A-Z2-7]{5}-[A-Z2-7]{5}", x) for x in codes)
    assert c.get("/api/notifications").status_code == 200
    stored = _all(app, "SELECT code_hash FROM mfa_recovery_codes WHERE user_id = (SELECT id FROM users WHERE email = %s)", (PM[0],))
    assert len(stored) == 10
    assert all(codes[0].replace("-", "") not in row["code_hash"] for row in stored)

    # lost authenticator: a recovery code signs in exactly once
    c.get("/logout")
    r = _post_login(c, *PM)
    assert "/mfa-verify" in r.headers["Location"]
    csrf2 = get_csrf_from_html(c.get("/mfa-verify").get_data(as_text=True))
    r_ok = c.post("/mfa-verify", data={"code": codes[0].lower(), "csrf_token": csrf2})
    assert r_ok.status_code == 302 and "/mfa-verify" not in r_ok.headers["Location"]
    assert c.get("/api/nav").status_code == 200
    c.get("/logout")
    _post_login(c, *PM)
    csrf3 = get_csrf_from_html(c.get("/mfa-verify").get_data(as_text=True))
    r_reuse = c.post("/mfa-verify", data={"code": codes[0], "csrf_token": csrf3})
    assert r_reuse.status_code == 401


def test_a05_mfa_pending_state_expires_and_dies_on_password_change(app):
    c = app.test_client()
    csrf = login_as(c, *PM)
    secret, _ = _enroll_mfa(c, csrf, PM[1])
    c.get("/logout")

    _post_login(c, *PM)
    with c.session_transaction() as sess:
        sess["mfa_pending_at"] = int(time.time()) - 3600
    r = c.post("/mfa-verify", data={"code": totp_code(secret, for_time=_now()), "csrf_token": "x"})
    assert r.status_code in (302, 403)
    assert c.get("/mfa-verify").status_code == 302

    _post_login(c, *PM)
    _exec(app, "UPDATE users SET session_version = session_version + 1 WHERE email = %s", (PM[0],))
    csrf2 = get_csrf_from_html(c.get("/mfa-verify").get_data(as_text=True))
    r2 = c.post("/mfa-verify", data={"code": totp_code(secret, for_time=_now()), "csrf_token": csrf2})
    assert r2.status_code == 302 and r2.headers["Location"].endswith("/login")
    assert c.get("/api/nav").status_code == 401


def test_a05_owner_can_reset_mfa_and_sessions_are_revoked(app):
    victim = app.test_client()
    csrf = login_as(victim, *PM)
    _enroll_mfa(victim, csrf, PM[1])
    owner = app.test_client()
    csrf_o = login_as(owner, *OWNER)
    uid = _one(app, "SELECT id FROM users WHERE email = %s", (PM[0],))["id"]

    pm_client = app.test_client()
    login_as(pm_client, *EDITOR)
    csrf_e = _csrf_for(pm_client)
    assert pm_client.post(f"/admin/api/users/{uid}/reset-mfa", headers={"X-CSRF-Token": csrf_e}, json={}).status_code == 403

    r = owner.post(f"/admin/api/users/{uid}/reset-mfa", headers={"X-CSRF-Token": csrf_o}, json={})
    assert r.status_code == 200
    row = _one(app, "SELECT totp_enabled, totp_secret_encrypted FROM users WHERE id = %s", (uid,))
    assert row["totp_enabled"] is False and row["totp_secret_encrypted"] == ""
    assert _one(app, "SELECT COUNT(*) AS c FROM mfa_recovery_codes WHERE user_id = %s", (uid,))["c"] == 0
    assert victim.get("/api/nav").status_code == 401
    assert _one(app, "SELECT id FROM audit_log WHERE action = 'mfa_reset_by_admin' AND entity_id = %s", (str(uid),)) is not None
    assert owner.post(f"/admin/api/users/{_one(app, 'SELECT id FROM users WHERE email = %s', (OWNER[0],))['id']}/reset-mfa", headers={"X-CSRF-Token": csrf_o}, json={}).status_code == 400


def test_a05_create_admin_forces_password_change(app, test_db_url):
    from scripts.create_admin import create_owner_account

    uid = create_owner_account("a05-owner@example.com", "A05 Owner", "VeryStrongAdminPass!2026", test_db_url, force_pw_change=True)
    try:
        assert _one(app, "SELECT force_pw_change FROM users WHERE id = %s", (uid,))["force_pw_change"] is True
    finally:
        _exec(app, "DELETE FROM employees WHERE user_id = %s", (uid,))
        _exec(app, "DELETE FROM users WHERE id = %s", (uid,))


# ---------------------------------------------------------------- A-10


def test_a10_reauth_endpoints_are_throttled_and_new_password_must_differ(app):
    c = app.test_client()
    csrf = login_as(c, *BD)
    statuses = [
        c.post("/api/auth/change-password", headers={"X-CSRF-Token": csrf}, json={"current_password": "nope-nope", "new_password": "BrandNewPassword!1"}).status_code
        for _ in range(7)
    ]
    assert statuses[:5] == [401] * 5 and statuses[5:] == [429, 429]
    r = c.post("/api/auth/mfa/disable", headers={"X-CSRF-Token": csrf}, json={"current_password": BD[1], "code": ""})
    assert r.status_code == 429
    _clear_attempts(app)
    same = c.post("/api/auth/change-password", headers={"X-CSRF-Token": csrf}, json={"current_password": BD[1], "new_password": BD[1]})
    assert same.status_code == 400


def test_a10_totp_step_consumed_on_disable_and_rotate(app):
    c = app.test_client()
    csrf = login_as(c, *ACCOUNTS)
    secret, _ = _enroll_mfa(c, csrf, ACCOUNTS[1])
    code_now = totp_code(secret, for_time=_now())
    r = c.post("/api/auth/mfa/setup", headers={"X-CSRF-Token": csrf}, json={"current_password": ACCOUNTS[1], "code": code_now})
    assert r.status_code == 200
    step = _one(app, "SELECT totp_last_used_step AS s FROM users WHERE email = %s", (ACCOUNTS[0],))["s"]
    assert step == _now() // 30
    replay = c.post("/api/auth/mfa/disable", headers={"X-CSRF-Token": csrf}, json={"current_password": ACCOUNTS[1], "code": code_now})
    assert replay.status_code == 401
    ok = c.post("/api/auth/mfa/disable", headers={"X-CSRF-Token": csrf}, json={"current_password": ACCOUNTS[1], "code": totp_code(secret, for_time=_now() + 30)})
    assert ok.status_code == 200 and ok.get_json()["totp_enabled"] is False


# ---------------------------------------------------------------- A-11


def test_a11_non_ascii_csrf_token_gets_403_not_500(app):
    c = app.test_client()
    login_as(c, *OWNER)
    r = c.post("/admin/api/settings", headers={"X-CSRF-Token": "é-token"}, json={"key": "x", "value": 1})
    assert r.status_code == 403
    r2 = c.post("/logout", data={"csrf_token": "é"})
    assert r2.status_code == 403


def test_a11_csrf_exemptions_are_segment_bounded():
    from app import _csrf_exempt

    assert _csrf_exempt("/api/v1/mcp")
    assert _csrf_exempt("/api/v1/mcp/tools")
    assert _csrf_exempt("/api/v1/attendance/push")
    assert _csrf_exempt("/api/v1/webhooks/framer")
    assert _csrf_exempt("/api/public/v1/website/contact")
    assert not _csrf_exempt("/api/v1/mcp-admin/tokens")
    assert not _csrf_exempt("/api/v1/attendance/push-config")


# ---------------------------------------------------------------- A-07 / A-16


def test_a07_csp_uses_nonce_and_drops_unsafe_inline_scripts(app):
    c = app.test_client()
    login_as(c, *OWNER)
    r = c.get("/admin")
    csp = r.headers["Content-Security-Policy"]
    script_src = re.search(r"script-src ([^;]+)", csp).group(1)
    assert "'unsafe-inline'" not in script_src and "jsdelivr" not in csp
    for directive in ("base-uri 'self'", "form-action 'self'", "object-src 'none'", "frame-ancestors 'none'"):
        assert directive in csp
    nonce = re.search(r"'nonce-([^']+)'", script_src).group(1)
    html = r.get_data(as_text=True)
    inline = re.findall(r"<script(?![^>]*\bsrc=)([^>]*)>", html)
    assert inline and all(f'nonce="{nonce}"' in attrs for attrs in inline)
    assert r.headers["Permissions-Policy"] and r.headers["Cross-Origin-Opener-Policy"] == "same-origin"
    other = app.test_client().get("/login").headers["Content-Security-Policy"]
    assert other != csp


def test_a16_no_store_on_sensitive_and_versioned_static(app):
    c = app.test_client()
    login_as(c, *OWNER)
    for path in ("/admin", "/api/nav", "/settings"):
        assert "no-store" in c.get(path).headers.get("Cache-Control", ""), path
    assert "no-store" in app.test_client().get("/login").headers.get("Cache-Control", "")

    html = c.get("/admin").get_data(as_text=True)
    m = re.search(r'/static/js/brand\.js\?v=([0-9a-f]{10})', html)
    assert m, "static assets must carry a content-hash version"
    versioned = c.get(f"/static/js/brand.js?v={m.group(1)}")
    assert "immutable" in versioned.headers["Cache-Control"]
    plain = c.get("/static/js/brand.js")
    assert "immutable" not in plain.headers["Cache-Control"]


# ---------------------------------------------------------------- A-12


def _strict_env(monkeypatch, test_db_url, **over):
    base = {
        "SECRET_KEY": "Zq7LmW2xRt9VbN4dKc6HyPa1JuGe0sFoTi5A",
        "INTEGRATION_ENCRYPTION_KEY": "Vb3NdKc8HyPq1JuGe5sFoTi2AzXw7LmW9xRt",
        "DEVICE_PUSH_SHARED_SALT": "d" * 20,
        "FRAMER_WEBHOOK_SECRET": "",
        "APP_BASE_URL": "https://app.example.test",
        "PUBLIC_SITE_URL": "https://www.example.test",
        "ALLOW_INSECURE_DEV": "0",
        "FLASK_ENV": "",
        "DATABASE_URL": test_db_url,
    }
    base.update(over)
    for k, v in base.items():
        if v is None:
            monkeypatch.delenv(k, raising=False)
        else:
            monkeypatch.setenv(k, v)


def test_a12_strict_mode_is_the_default_without_flask_env(app, test_db_url, monkeypatch):
    _strict_env(monkeypatch, test_db_url, INTEGRATION_ENCRYPTION_KEY=None)
    with pytest.raises(RuntimeError, match="INTEGRATION_ENCRYPTION_KEY"):
        create_app({"DATABASE_URL": test_db_url})
    _strict_env(monkeypatch, test_db_url, DEVICE_PUSH_SHARED_SALT=None)
    with pytest.raises(RuntimeError, match="DEVICE_PUSH_SHARED_SALT"):
        create_app({"DATABASE_URL": test_db_url})
    _strict_env(monkeypatch, test_db_url, INTEGRATION_ENCRYPTION_KEY="change-me-to-a-separate-encryption-key")
    with pytest.raises(RuntimeError, match="INTEGRATION_ENCRYPTION_KEY"):
        create_app({"DATABASE_URL": test_db_url})
    _strict_env(monkeypatch, test_db_url, INTEGRATION_ENCRYPTION_KEY="Zq7LmW2xRt9VbN4dKc6HyPa1JuGe0sFoTi5A")
    with pytest.raises(RuntimeError, match="distinct"):
        create_app({"DATABASE_URL": test_db_url})
    _strict_env(monkeypatch, test_db_url)
    with pytest.raises(RuntimeError, match="default development database password"):
        create_app({"DATABASE_URL": "postgresql://storyzenic:storyzenic_dev_pass@localhost:5432/x"})


def test_a12_cookie_secure_and_hosts_default_to_strict(app, test_db_url, monkeypatch):
    _strict_env(monkeypatch, test_db_url)
    monkeypatch.setenv("SESSION_COOKIE_SECURE", "0")
    strict_app = create_app({"DATABASE_URL": test_db_url})
    assert strict_app.config["SESSION_COOKIE_SECURE"] is True
    r = strict_app.test_client().get("/login", headers={"Host": "localhost"})
    assert r.status_code == 404
    monkeypatch.delenv("SESSION_COOKIE_SECURE")
    monkeypatch.setenv("ALLOW_INSECURE_DEV", "1")
    dev_app = create_app({"DATABASE_URL": test_db_url, "SECRET_KEY": "dev-insecure-change-me"})
    assert dev_app.config["SESSION_COOKIE_SECURE"] is False
    from app.db import init_pool

    init_pool(test_db_url)


def test_a12_vault_and_device_salt_fail_closed_outside_dev(monkeypatch):
    from app.blueprints.attendance import hash_device_token
    from app.crypto_vault import encrypt_credentials

    monkeypatch.setenv("ALLOW_INSECURE_DEV", "0")
    monkeypatch.delenv("FLASK_ENV", raising=False)
    monkeypatch.delenv("INTEGRATION_ENCRYPTION_KEY", raising=False)
    with pytest.raises(RuntimeError):
        encrypt_credentials({"k": "v"})
    monkeypatch.delenv("DEVICE_PUSH_SHARED_SALT", raising=False)
    with pytest.raises(RuntimeError):
        hash_device_token("tok")
    monkeypatch.setenv("INTEGRATION_ENCRYPTION_KEY", "change-me-to-a-separate-encryption-key")
    with pytest.raises(RuntimeError):
        encrypt_credentials({"k": "v"})
    monkeypatch.setenv("ALLOW_INSECURE_DEV", "1")
    assert hash_device_token("tok")
    assert encrypt_credentials({"k": "v"})


# ---------------------------------------------------------------- A-13


def test_a13_vault_kdf_purpose_separation_and_legacy_compat(monkeypatch):
    from app import crypto_vault as cv

    monkeypatch.setenv("INTEGRATION_ENCRYPTION_KEY", "passphrase-for-vault-test-0123456789")
    monkeypatch.delenv("INTEGRATION_ENCRYPTION_PREVIOUS_KEYS", raising=False)
    cv._fernets_for.cache_clear()
    raw = "passphrase-for-vault-test-0123456789"
    assert cv._base_key(raw) != cv._legacy_key(raw)

    legacy_token = Fernet(cv._legacy_key(raw)).encrypt(b'{"secret":"OLD"}').decode()
    assert cv.decrypt_credentials(legacy_token, purpose=cv.PURPOSE_TOTP) == {"secret": "OLD"}

    tok = cv.encrypt_credentials({"secret": "NEW"}, purpose=cv.PURPOSE_TOTP)
    assert cv.decrypt_credentials(tok, purpose=cv.PURPOSE_TOTP) == {"secret": "NEW"}
    assert cv.decrypt_credentials(tok, purpose=cv.PURPOSE_CREDENTIALS) == {}
    assert cv.decrypt_credentials(tok, purpose=cv.PURPOSE_BANK_PII) == {}
    pii = cv.encrypt_sensitive_field("123456789", force=True)
    assert pii.startswith("enc:v1:") and cv.decrypt_sensitive_field(pii) == "123456789"

    fernet_key = Fernet.generate_key().decode()
    monkeypatch.setenv("INTEGRATION_ENCRYPTION_KEY", fernet_key)
    assert cv._base_key(fernet_key) == fernet_key.encode()
    assert cv.decrypt_credentials(cv.encrypt_credentials({"a": "b"})) == {"a": "b"}


# ---------------------------------------------------------------- A-20


def test_a20_error_logs_never_contain_psycopg_row_data(app, caplog):
    import psycopg

    from app import _exception_summary, _safe_traceback

    secret_hash = "scrypt:32768:8:1$SUPERSECRETHASH$deadbeef"
    with app.app_context():
        with pytest.raises(psycopg.errors.NotNullViolation) as ei:
            with db_cursor(commit=False) as cur:
                cur.execute(
                    "INSERT INTO users (email, password_hash, full_name, designation_id) VALUES (%s, %s, NULL, 1)",
                    ("leak-test@example.com", secret_hash),
                )
        exc = ei.value
        from app.db import get_conn

        get_conn().rollback()
    assert secret_hash in str(exc) or "leak-test@example.com" in str(exc)
    summary = _exception_summary(exc)
    flat = repr(summary) + _safe_traceback(exc)
    assert secret_hash not in flat and "leak-test@example.com" not in flat
    assert summary["type"] == "NotNullViolation" and summary["sqlstate"] == "23502"

    app.config["PROPAGATE_EXCEPTIONS"] = False
    view_name = "core.dashboard"
    orig = app.view_functions[view_name]

    def boom():
        raise psycopg.errors.DataError("DETAIL: Failing row contains (password_hash=" + secret_hash + ")")

    c = app.test_client()
    login_as(c, *OWNER)
    app.view_functions[view_name] = boom
    try:
        with caplog.at_level("ERROR", logger="storyzenic.http"):
            r = c.get("/")
        assert r.status_code == 500
    finally:
        app.view_functions[view_name] = orig
        app.config["PROPAGATE_EXCEPTIONS"] = True
    logged = "\n".join(rec.getMessage() for rec in caplog.records)
    assert "unhandled_500" in logged and secret_hash not in logged


# ---------------------------------------------------------------- shared fixtures for data-level tests


@pytest.fixture()
def deliverables(app):
    """One deliverable assigned to the seeded editor and one assigned to nobody."""
    with app.app_context():
        proj = query_one("SELECT id, client_id FROM projects ORDER BY id LIMIT 1")
        emp = query_one("SELECT id FROM employees WHERE work_email = 'editor@storyzenic.com'")
        ids = {}
        with db_cursor(commit=True) as cur:
            for key, editor in (("mine", emp["id"]), ("other", None)):
                cur.execute(
                    """
                    INSERT INTO deliverables (project_id, client_id, title, stage, sla_hours, due_at, sla_status, assigned_editor_id)
                    VALUES (%s, %s, %s, 'rough_cut', 48, NOW() + INTERVAL '1 day', 'at_risk', %s) RETURNING id
                    """,
                    (proj["id"], proj["client_id"], f"A-remediation {key} deliverable", editor),
                )
                ids[key] = cur.fetchone()["id"]
    yield ids
    with app.app_context():
        with db_cursor(commit=True) as cur:
            cur.execute("DELETE FROM custom_field_values WHERE entity_type = 'deliverable' AND entity_id = ANY(%s)", (list(ids.values()),))
            cur.execute("DELETE FROM deliverables WHERE id = ANY(%s)", (list(ids.values()),))


def _json_headers(csrf):
    return {"X-CSRF-Token": csrf}


# ---------------------------------------------------------------- A-03


def test_a03_bank_details_encrypted_in_approvals_masked_in_api_and_scrubbed_after_decision(app):
    from app.crypto_vault import decrypt_sensitive_field

    editor = app.test_client()
    csrf_ed = login_as(editor, *EDITOR)
    acct, routing, wallet = "5566778899001", "021000021", "01711223344"
    r = editor.post(
        "/admin/api/profile/bank-change",
        headers=_json_headers(csrf_ed),
        json={"bank_name": "Test Bank", "bank_account_number": acct, "bank_routing_number": routing, "wallet_number": wallet, "reason": "A-03"},
    )
    assert r.status_code == 201
    appr_id = r.get_json()["approval_id"]

    raw = _one(app, "SELECT payload_json FROM approvals WHERE id = %s", (appr_id,))["payload_json"]
    for value in (acct, routing, wallet):
        assert value not in str(raw)
    assert raw["bank_account_number"].startswith("enc:v1:")

    pm = app.test_client()
    login_as(pm, *PM)
    listing = pm.get("/admin/api/approvals")
    assert listing.status_code == 200
    body = listing.get_data(as_text=True)
    assert acct not in body and routing not in body and wallet not in body
    row = next(a for a in listing.get_json()["approvals"] if a["id"] == appr_id)
    assert row["payload_json"]["bank_account_number"] == "****" + acct[-4:]
    assert pm.get(f"/admin/api/approvals/{appr_id}/payload").status_code == 403

    owner = app.test_client()
    csrf_o = login_as(owner, *OWNER)
    full = owner.get(f"/admin/api/approvals/{appr_id}/payload")
    assert full.status_code == 200 and full.get_json()["payload"]["bank_account_number"] == acct
    assert _one(app, "SELECT id FROM audit_log WHERE action = 'approval_payload_viewed' AND entity_id = %s", (str(appr_id),)) is not None

    dec = owner.post(f"/admin/api/approvals/{appr_id}/decide", headers=_json_headers(csrf_o), json={"decision": "approved"})
    assert dec.status_code == 200
    assert acct not in dec.get_data(as_text=True)
    stored = _one(app, "SELECT payload_json FROM approvals WHERE id = %s", (appr_id,))["payload_json"]
    assert "bank_account_number" not in stored and "wallet_number" not in stored and stored["bank_name"] == "Test Bank"
    emp = _one(app, "SELECT bank_account_number, wallet_number FROM employees WHERE work_email = 'editor@storyzenic.com'")
    assert decrypt_sensitive_field(emp["bank_account_number"]) == acct and decrypt_sensitive_field(emp["wallet_number"]) == wallet


def test_a03_approvals_listing_limited_to_modules_the_viewer_can_see(app):
    from app.approvals import create_approval_request

    with app.app_context():
        creator = query_one("SELECT id FROM users WHERE email = %s", (BD[0],))
        appr_id = create_approval_request("payment", None, "payment_review", {"x": 1}, "A-03 visibility", creator["id"])
    pm = app.test_client()
    login_as(pm, *PM)
    ids = {a["id"] for a in pm.get("/admin/api/approvals").get_json()["approvals"]}
    assert appr_id not in ids
    acc = app.test_client()
    login_as(acc, *ACCOUNTS)
    assert appr_id in {a["id"] for a in acc.get("/admin/api/approvals").get_json()["approvals"]}


def test_a03_migration_scrubs_decided_plaintext_payloads(app, test_db_url):
    import json
    from pathlib import Path

    import psycopg

    _exec(
        app,
        """
        INSERT INTO approvals (entity_type, entity_id, action_type, payload_json, creator_id, status, approver_id, decided_at)
        VALUES ('employee_bank', 1, 'bank_detail_update', %s, (SELECT id FROM users WHERE email = %s), 'approved',
                (SELECT id FROM users WHERE email = %s), NOW())
        """,
        (json.dumps({"bank_name": "B", "bank_account_number": "111122223333"}), EDITOR[0], OWNER[0]),
    )
    sql = (Path(__file__).resolve().parent.parent / "migrations" / "024_a_auth_hardening.sql").read_text()
    with psycopg.connect(test_db_url) as conn:
        conn.execute(sql)
        conn.execute(sql)
        conn.commit()
    row = _one(app, "SELECT payload_json FROM approvals WHERE action_type = 'bank_detail_update' AND status = 'approved' ORDER BY id DESC LIMIT 1")
    assert "bank_account_number" not in row["payload_json"] and row["payload_json"]["bank_name"] == "B"


# ---------------------------------------------------------------- A-04 / A-14 / A-15


def _setting(app, key):
    row = _one(app, "SELECT value_json FROM system_settings WHERE key = %s", (key,))
    return row["value_json"] if row else None


def test_a04_system_settings_registry_validation_and_dual_control(app):
    accounts = app.test_client()
    csrf = login_as(accounts, *ACCOUNTS)
    h = _json_headers(csrf)
    assert accounts.post("/admin/api/settings", headers=h, json={"key": "anything_goes", "value": 1}).status_code == 400
    for bad in ({"percent": -50}, {"percent": 500}, {"percent": "abc"}, {"percent": float("nan")}, {"pct": 5}, 12):
        r = accounts.post("/admin/api/settings", headers=h, json={"key": "tax_withholding_percent", "value": bad})
        assert r.status_code == 400, bad

    before = _setting(app, "tax_withholding_percent")
    r = accounts.post("/admin/api/settings", headers=h, json={"key": "tax_withholding_percent", "value": {"percent": 7.5}})
    assert r.status_code == 202
    appr_id = r.get_json()["pending_approval_id"]
    assert _setting(app, "tax_withholding_percent") == before

    same_user = accounts.post(f"/admin/api/approvals/{appr_id}/decide", headers=h, json={"decision": "approved"})
    assert same_user.status_code == 403
    assert _setting(app, "tax_withholding_percent") == before

    owner = app.test_client()
    csrf_o = login_as(owner, *OWNER)
    ok = owner.post(f"/admin/api/approvals/{appr_id}/decide", headers=_json_headers(csrf_o), json={"decision": "approved"})
    assert ok.status_code == 200
    assert _setting(app, "tax_withholding_percent") == {"percent": 7.5}
    owner_row = _one(app, "SELECT actor_email FROM audit_log WHERE action = 'setting_updated' AND entity_id = 'tax_withholding_percent' ORDER BY id DESC LIMIT 1")
    assert owner_row["actor_email"] == OWNER[0]
    _exec(app, "UPDATE system_settings SET value_json = %s::jsonb WHERE key = 'tax_withholding_percent'", ('{"percent": 0.0, "note": "Confirm with company accountant"}',))

    r_nf = accounts.post("/admin/api/settings", headers=h, json={"key": "duplicate_punch_merge_minutes", "value": {"minutes": 3}})
    assert r_nf.status_code == 200 and _setting(app, "duplicate_punch_merge_minutes") == {"minutes": 3}
    _exec(app, "UPDATE system_settings SET value_json = '{\"minutes\": 2}'::jsonb WHERE key = 'duplicate_punch_merge_minutes'")


def test_a04_module_settings_require_that_modules_approve_right_and_financial_keys_need_approval(app):
    accounts = app.test_client()
    csrf = login_as(accounts, *ACCOUNTS)
    h = _json_headers(csrf)
    assert accounts.post("/settings/api/crm", headers=h, json={"followup_sla_days": 5}).status_code == 403
    assert accounts.post("/settings/api/production", headers=h, json={"sla_warning_percent": 70}).status_code == 403

    owner = app.test_client()
    csrf_o = login_as(owner, *OWNER)
    ho = _json_headers(csrf_o)
    slabs = [{"up_to": 400000, "percent": 2}, {"up_to": None, "percent": 20}]
    r = owner.post("/settings/api/payroll", headers=ho, json={"settings": {"tax_slabs_bdt": slabs, "pay_cycle_cutoff_day": 20}})
    assert r.status_code == 202
    body = r.get_json()
    assert body["pending_settings"] == ["tax_slabs_bdt"]
    cfg = body["settings"]
    assert cfg["pay_cycle_cutoff_day"] == 20 and cfg["tax_slabs_bdt"][0]["percent"] == 0

    r_acc = accounts.post(f"/admin/api/approvals/{body['pending_approval_id']}/decide", headers=h, json={"decision": "approved"})
    assert r_acc.status_code == 200
    after = owner.get("/settings/api/payroll").get_json()["settings"]
    assert after["tax_slabs_bdt"] == [{"up_to": 400000.0, "percent": 2.0}, {"up_to": None, "percent": 20.0}]
    _exec(app, "DELETE FROM module_settings WHERE module_key = 'payroll'")


def test_a14_module_setting_validation_rejects_hostile_values(app):
    from app.settings_engine import _validate_module_setting as v

    with app.app_context():
        for module, key, bad in [
            ("accounting", "tax_vat_percent", 1000),
            ("accounting", "tax_vat_percent", -1),
            ("accounting", "tax_vat_percent", float("nan")),
            ("accounting", "tax_vat_percent", float("inf")),
            ("accounting", "tax_vat_percent", "NaN"),
            ("accounting", "default_currency", "ZZZ"),
            ("accounting", "default_currency", "usd; DROP"),
            ("accounting", "invoice_prefix", "bad prefix"),
            ("accounting", "invoice_prefix", "X" * 40),
            ("payroll", "pay_cycle_cutoff_day", 0),
            ("payroll", "pay_cycle_cutoff_day", 40),
            ("automations", "max_retries", 10_000),
            ("automations", "max_retries", -1),
            ("clients", "default_extra_revision_fee", -5),
            ("attendance", "half_day_hours", 99),
            ("production", "allowed_link_domains", ["not a host"]),
            ("production", "allowed_link_domains", {"a": 1}),
            ("production", "default_turnaround_hours", {"YouTube": "x"}),
            ("production", "default_turnaround_hours", {"k": [1]}),
            ("helpdesk", "priority_slas_hours", {"urgent": 2, "bogus": 3}),
            ("crm", "pipeline_stages", [{"key": "a", "label": "A"}, {"key": "a", "label": "B"}]),
            ("crm", "pipeline_stages", ["new"]),
            ("crm", "pipeline_stages", [{"key": "Bad Key", "label": "x"}]),
            ("crm", "lead_sources", [{"nested": 1}]),
            ("crm", "lead_sources", ["x"] * 500),
            ("accounting", "payment_channels", [{"name": "Wise", "fee_percent": 500}]),
        ]:
            with pytest.raises(ValueError):
                v(module, key, bad)
        assert v("accounting", "default_currency", "usd") == "USD"
        assert v("accounting", "tax_vat_percent", "7.5") == 7.5
        assert v("accounting", "invoice_prefix", " INV ") == "INV"
        assert v("production", "allowed_link_domains", ["Drive.Google.com"]) == ["drive.google.com"]
        assert v("payroll", "pay_cycle_cutoff_day", "25") == 25


def test_a14_custom_field_options_validated_via_api(app):
    c = app.test_client()
    csrf = login_as(c, *OWNER)
    h = _json_headers(csrf)
    base = {"entity_type": "lead", "label": "A14 Field", "field_type": "select"}
    assert c.post("/settings/api/custom-fields", headers=h, json={**base, "options_json": {"a": 1}}).status_code == 400
    assert c.post("/settings/api/custom-fields", headers=h, json={**base, "options_json": [{"x": 1}]}).status_code == 400
    assert c.post("/settings/api/custom-fields", headers=h, json={**base, "options_json": ["x"] * 101}).status_code == 400
    assert c.post("/settings/api/custom-fields", headers=h, json={**base, "label": "L" * 101}).status_code == 400
    ok = c.post("/settings/api/custom-fields", headers=h, json={**base, "options_json": ["a", "b"]})
    assert ok.status_code == 201
    _exec(app, "DELETE FROM custom_field_definitions WHERE label = 'A14 Field'")


def test_a15_config_changes_are_audited_atomically(app, monkeypatch):
    import app.settings_engine as se

    with app.app_context():
        monkeypatch.setattr(se, "log_audit", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("audit failed")))
        with pytest.raises(RuntimeError):
            se.save_module_settings("crm", {"followup_sla_days": 9}, None)
    row = _one(app, "SELECT value_json FROM module_settings WHERE module_key = 'crm' AND setting_key = 'followup_sla_days'")
    assert row is None or row["value_json"] != {"value": 9}
    monkeypatch.undo()

    owner = app.test_client()
    csrf = login_as(owner, *OWNER)
    h = _json_headers(csrf)
    r = owner.post("/settings/api/custom-fields", headers=h, json={"entity_type": "lead", "label": "A15 Audited", "field_type": "text"})
    assert r.status_code == 201
    fid = r.get_json()["field"]["id"]
    assert _one(app, "SELECT id FROM audit_log WHERE action = 'custom_field_created' AND entity_id = 'lead.a15_audited'") is not None
    assert owner.post(f"/settings/api/custom-fields/{fid}/toggle", headers=h, json={}).status_code == 200
    assert _one(app, "SELECT id FROM audit_log WHERE action = 'custom_field_toggled' AND entity_id = %s", (str(fid),)) is not None
    lead = _one(app, "SELECT id FROM leads ORDER BY id LIMIT 1")
    owner.post(f"/settings/api/custom-fields/{fid}/toggle", headers=h, json={})
    assert owner.post(f"/settings/api/custom-fields/lead/{lead['id']}", headers=h, json={"values": {"a15_audited": "hello"}}).status_code == 200
    assert _one(app, "SELECT id FROM audit_log WHERE action = 'custom_values_updated' AND entity_id = %s", (f"lead:{lead['id']}",)) is not None

    assert owner.post("/admin/api/access/wiki", headers=h, json={"designations": {"bd": {"can_view": True}}}).status_code == 200
    audit = _one(app, "SELECT actor_email FROM audit_log WHERE action = 'access_rules_updated' AND entity_id = 'wiki' ORDER BY id DESC LIMIT 1")
    assert audit["actor_email"] == OWNER[0]
    _exec(app, "DELETE FROM custom_field_values WHERE field_key = 'a15_audited'")
    _exec(app, "DELETE FROM custom_field_definitions WHERE field_key = 'a15_audited'")


# ---------------------------------------------------------------- A-17


def test_a17_client_designation_is_hard_denied_outside_portal(app):
    _exec(
        app,
        """
        INSERT INTO access_rules (module_key, module_title, module_group, route_path, icon_key, sort_order, designation_id, can_view, can_create, can_edit, can_approve)
        SELECT module_key, module_title, module_group, route_path, icon_key, sort_order, (SELECT id FROM designations WHERE code = 'client'), TRUE, TRUE, TRUE, TRUE
        FROM access_rules WHERE module_key = 'crm' LIMIT 1
        ON CONFLICT (module_key, designation_id) WHERE designation_id IS NOT NULL DO UPDATE SET can_view = TRUE
        """,
    )
    try:
        c = app.test_client()
        login_as(c, *CLIENT)
        nav = {i["key"] for i in c.get("/api/nav").get_json()["items"]}
        assert nav == {"portal"}
        assert c.get("/crm").status_code == 403
        assert c.get("/settings/api/custom-fields?entity_type=lead").status_code == 403
        from app.rbac import has_permission

        with app.app_context():
            client_user = query_one("SELECT u.*, d.code AS designation_code FROM users u JOIN designations d ON d.id = u.designation_id WHERE u.email = %s", (CLIENT[0],))
            owner_user = query_one("SELECT u.*, d.code AS designation_code FROM users u JOIN designations d ON d.id = u.designation_id WHERE u.email = %s", (OWNER[0],))
            assert not has_permission(client_user, "crm", "view")
            assert has_permission(client_user, "portal", "view")
            assert not has_permission(owner_user, "portal", "view")
    finally:
        _exec(app, "DELETE FROM access_rules WHERE module_key = 'crm' AND designation_id = (SELECT id FROM designations WHERE code = 'client')")


def test_a17_access_matrix_rejects_cross_grants(app):
    owner = app.test_client()
    csrf = login_as(owner, *OWNER)
    h = _json_headers(csrf)
    assert owner.post("/admin/api/access/crm", headers=h, json={"designations": {"client": {"can_view": True}}}).status_code == 400
    assert owner.post("/admin/api/access/portal", headers=h, json={"designations": {"pm": {"can_view": True}}}).status_code == 400
    assert owner.post("/admin/api/access/crm", headers=h, json={"designations": {"client": {"can_view": False}}}).status_code == 200
    assert _one(app, "SELECT COUNT(*) AS c FROM access_rules ar JOIN designations d ON d.id = ar.designation_id WHERE d.code = 'client' AND ar.module_key = 'crm'")["c"] == 0


# ---------------------------------------------------------------- A-18


def _client_project(app):
    with app.app_context():
        user = query_one("SELECT id, client_id FROM users WHERE email = %s", (CLIENT[0],))
        proj = query_one("SELECT id, contract_id FROM projects WHERE client_id = %s ORDER BY id LIMIT 1", (user["client_id"],))
        if proj["contract_id"]:
            with db_cursor(commit=True) as cur:
                cur.execute(
                    "UPDATE contract_versions cv SET retainer_credits_remaining = 50 FROM contracts c WHERE cv.contract_id = c.id AND c.id = %s AND cv.version_number = c.current_version",
                    (proj["contract_id"],),
                )
    return user["id"], proj["id"]


def test_a18_portal_inputs_bounded_links_restricted_and_briefs_rate_limited(app):
    uid, pid = _client_project(app)
    c = app.test_client()
    csrf = login_as(c, *CLIENT)
    h = _json_headers(csrf)
    url = "https://drive.google.com/drive/folders/a18"

    def brief(**over):
        body = {"project_id": pid, "title": "A18 brief", "raw_footage_url": url, "brief_notes": "ok"}
        body.update(over)
        return c.post("/portal/api/briefs", headers=h, json=body)

    assert brief(title="T" * 201).status_code == 400
    assert brief(brief_notes="N" * 5001).status_code == 400
    for bad in ("http://localhost/x", "http://169.254.169.254/latest", "http://drive.google.com@evil.example.com/x", "https://evil.example.com/x", "javascript:alert(1)"):
        assert brief(raw_footage_url=bad).status_code == 400, bad
    assert brief(raw_footage_url="https://sub.drive.google.com/a").status_code == 201

    _exec(app, "DELETE FROM login_attempts WHERE ip = %s", (f"brief|{uid}",))
    with app.app_context():
        with db_cursor(commit=True) as cur:
            for _ in range(20):
                cur.execute("INSERT INTO login_attempts (ip) VALUES (%s)", (f"brief|{uid}",))
    assert brief().status_code == 429
    _exec(app, "DELETE FROM login_attempts WHERE ip = %s", (f"brief|{uid}",))
    _exec(app, "DELETE FROM asset_links WHERE added_by = %s AND url LIKE 'https://%%drive.google.com/%%'", (uid,))

    deliv = _one(app, "SELECT id FROM deliverables WHERE client_id = (SELECT client_id FROM users WHERE id = %s) ORDER BY id LIMIT 1", (uid,))
    r = c.post(f"/portal/api/deliverables/{deliv['id']}/review-comments", headers=h, json={"body": "C" * 2001})
    assert r.status_code == 400
    r2 = c.post(f"/portal/api/deliverables/{deliv['id']}/decision", headers=h, json={"decision": "revision", "notes": "N" * 2001})
    assert r2.status_code == 400


def test_a18_external_link_validator():
    from app.utils import is_valid_external_link as ok

    assert ok("https://drive.google.com/x")
    assert not ok("http://localhost:5000/x")
    assert not ok("http://127.0.0.1/x")
    assert not ok("http://[::1]/x")
    assert not ok("http://10.1.2.3/x")
    assert not ok("http://trusted.com@evil.com/")
    assert not ok("https://intranet/")
    assert not ok("ftp://drive.google.com/x")
    assert ok("https://a.dropbox.com/x", ["dropbox.com"])
    assert not ok("https://notdropbox.com/x", ["dropbox.com"])
    assert not ok("https://dropbox.com.evil.io/x", ["dropbox.com"])


# ---------------------------------------------------------------- A-19


def test_a19_layout_validation_and_corrupt_layout_does_not_break_home(app, monkeypatch):
    c = app.test_client()
    csrf = login_as(c, *PM)
    h = _json_headers(csrf)
    assert c.post("/api/dashboard/layout", headers=h, json={"widgets": ["x"]}).status_code == 400
    assert c.post("/api/dashboard/layout", headers=h, json={"widgets": [{"id": "nope", "label": "x", "enabled": True}]}).status_code == 400
    assert c.post("/api/dashboard/layout", headers=h, json={"pinned_routes": 5}).status_code == 400
    assert c.post("/api/dashboard/layout", headers=h, json={"pinned_routes": [1, 2]}).status_code == 400
    ok = c.post("/api/dashboard/layout", headers=h, json={"widgets": [{"id": "kpis", "label": "K" * 500, "enabled": False}], "pinned_routes": ["/clients", "/not-a-nav-route"]})
    assert ok.status_code == 200
    layout = ok.get_json()["layout"]
    assert layout["pinned_routes"] == ["/clients"] and len(layout["widgets"][0]["label"]) <= 80

    uid = _one(app, "SELECT id FROM users WHERE email = %s", (PM[0],))["id"]
    _exec(app, "UPDATE user_dashboard_layouts SET widgets_json = '[\"x\"]'::jsonb, pinned_routes_json = '5'::jsonb WHERE user_id = %s", (uid,))
    assert c.get("/").status_code == 200
    _exec(app, "DELETE FROM user_dashboard_layouts WHERE user_id = %s", (uid,))


def test_a19_non_object_json_bodies_get_400_not_500(app):
    c = app.test_client()
    csrf = login_as(c, *OWNER)
    h = _json_headers(csrf)
    for path in (
        "/api/dashboard/layout",
        "/admin/api/access/crm",
        "/admin/api/settings",
        "/admin/api/profile/bank-change",
        "/settings/api/organization",
        "/settings/api/production",
        "/settings/api/custom-fields",
        "/api/auth/change-password",
        "/api/auth/mfa/disable",
    ):
        for body in (["a"], "text", 5):
            r = c.post(path, headers=h, json=body)
            assert r.status_code == 400, (path, body, r.status_code)
    r = c.post("/settings/api/organization", headers=h, json={"company_name": 5})
    assert r.status_code == 400


# ---------------------------------------------------------------- A-08


def test_a08_dashboard_hides_foreign_calendar_items_and_scopes_editor_sla(app, deliverables, monkeypatch):
    import app.blueprints.core as core_mod

    pm_id = _one(app, "SELECT id FROM users WHERE email = %s", (PM[0],))["id"]
    _exec(app, "DELETE FROM calendar_events WHERE title LIKE 'A08 %%'")
    _exec(
        app,
        """
        INSERT INTO calendar_events (title, category, start_at, end_at, created_by) VALUES
            ('A08 private reminder', 'personal_reminder', NOW() + INTERVAL '1 hour', NOW() + INTERVAL '2 hours', %s),
            ('A08 payment milestone', 'payment_milestone', NOW() + INTERVAL '1 hour', NOW() + INTERVAL '2 hours', %s),
            ('A08 shoot', 'client_shoot', NOW() + INTERVAL '1 hour', NOW() + INTERVAL '2 hours', %s)
        """,
        (pm_id, pm_id, pm_id),
    )
    captured: dict = {}
    monkeypatch.setattr(core_mod, "render_template", lambda tpl, **kw: captured.update(kw) or "ok")
    try:
        for creds, expect_milestone in ((EDITOR, False), (OWNER, True)):
            captured.clear()
            c = app.test_client()
            _post_login(c, *creds)
            assert c.get("/").status_code == 200
            titles = {e["title"] for e in captured["upcoming_events"]}
            assert "A08 private reminder" not in titles
            assert ("A08 payment milestone" in titles) is expect_milestone
        captured.clear()
        pm = app.test_client()
        _post_login(pm, *PM)
        pm.get("/")
        assert "A08 private reminder" in {e["title"] for e in captured["upcoming_events"]}

        captured.clear()
        bd = app.test_client()
        _post_login(bd, *BD)
        bd.get("/")
        assert captured["kpis"]["at_risk_deliverables"] == 0 and captured["kpis"]["active_deliverables"] == 0
        assert captured["module_counts"]["accounting"] == 0

        captured.clear()
        ed = app.test_client()
        _post_login(ed, *EDITOR)
        ed.get("/")
        total_at_risk = _one(app, "SELECT COUNT(*) AS c FROM deliverables WHERE sla_status IN ('at_risk','overdue') AND stage <> 'final_delivery'")["c"]
        mine = _one(app, "SELECT COUNT(*) AS c FROM deliverables WHERE sla_status IN ('at_risk','overdue') AND stage <> 'final_delivery' AND assigned_editor_id = (SELECT id FROM employees WHERE work_email = %s)", (EDITOR[0],))["c"]
        assert captured["kpis"]["at_risk_deliverables"] == mine < total_at_risk
    finally:
        _exec(app, "DELETE FROM calendar_events WHERE title LIKE 'A08 %%'")

    monkeypatch.undo()
    ed2 = app.test_client()
    login_as(ed2, *EDITOR)
    alerts = ed2.get("/api/notifications").get_json()["sla_alerts"]
    assert deliverables["mine"] in {a["id"] for a in alerts} or len(alerts) == 6
    assert deliverables["other"] not in {a["id"] for a in alerts}
    owner = app.test_client()
    login_as(owner, *OWNER)
    assert owner.get("/api/nav").status_code == 200


# ---------------------------------------------------------------- A-09


def test_a09_custom_field_values_are_row_scoped_for_editors_and_validated(app, deliverables):
    owner = app.test_client()
    csrf_o = login_as(owner, *OWNER)
    ho = _json_headers(csrf_o)
    r = owner.post("/settings/api/custom-fields", headers=ho, json={"entity_type": "deliverable", "label": "A09 Note", "field_type": "text"})
    assert r.status_code == 201
    others = [row["id"] for row in _all(app, "SELECT id FROM custom_field_definitions WHERE entity_type = 'deliverable' AND is_active AND field_key <> 'a09_note'")]
    _exec(app, "UPDATE custom_field_definitions SET is_active = FALSE WHERE id = ANY(%s)", (others,))
    try:
        for key in ("mine", "other"):
            assert owner.post(f"/settings/api/custom-fields/deliverable/{deliverables[key]}", headers=ho, json={"values": {"a09_note": f"zz9secret-{key}"}}).status_code == 200
        assert owner.post("/settings/api/custom-fields/deliverable/99999999", headers=ho, json={"values": {"a09_note": "x"}}).status_code == 404
        assert owner.get("/settings/api/custom-fields/deliverable/99999999").status_code == 404

        ed = app.test_client()
        csrf_e = login_as(ed, *EDITOR)
        he = _json_headers(csrf_e)
        assert ed.get(f"/settings/api/custom-fields/deliverable/{deliverables['mine']}").status_code == 200
        assert ed.post(f"/settings/api/custom-fields/deliverable/{deliverables['mine']}", headers=he, json={"values": {"a09_note": "edited"}}).status_code == 200
        assert ed.get(f"/settings/api/custom-fields/deliverable/{deliverables['other']}").status_code == 403
        assert ed.post(f"/settings/api/custom-fields/deliverable/{deliverables['other']}", headers=he, json={"values": {"a09_note": "hijack"}}).status_code == 403
        assert _one(app, "SELECT value_text FROM custom_field_values WHERE entity_type = 'deliverable' AND entity_id = %s AND field_key = 'a09_note'", (deliverables["other"],))["value_text"] == "zz9secret-other"

        labels = [x["label"] for x in ed.get("/api/command/search?q=zz9secret").get_json()["results"]]
        assert not any(f"#{deliverables['other']} " in lbl for lbl in labels)
        owner_labels = [x["label"] for x in owner.get("/api/command/search?q=zz9secret").get_json()["results"]]
        assert any(f"#{deliverables['other']} " in lbl for lbl in owner_labels)

        wild = owner.get("/api/command/search?q=%25%25").get_json()["results"]
        assert not any("Custom Field" == x["meta"] for x in wild)
        wild2 = owner.get("/api/command/search?q=__").get_json()["results"]
        assert not any("Custom Field" == x["meta"] for x in wild2)
    finally:
        _exec(app, "UPDATE custom_field_definitions SET is_active = TRUE WHERE id = ANY(%s)", (others,))
        _exec(app, "DELETE FROM custom_field_values WHERE field_key = 'a09_note'")
        _exec(app, "DELETE FROM custom_field_definitions WHERE field_key = 'a09_note'")
