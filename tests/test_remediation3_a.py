"""Round-3 remediation tests for audit area A (R3-A-01 .. R3-A-11)."""
from __future__ import annotations

import base64
import json
import threading
from datetime import datetime, timezone

from cryptography.fernet import Fernet
from psycopg.types.json import Jsonb

from app.db import db_cursor, query_one
from app.mfa import totp_code
from tests.conftest import get_csrf_from_html, login_as

OWNER = ("owner@storyzenic.com", "StoryZenic!2026")
ACCOUNTS = ("accounts@storyzenic.com", "Accounts!2026")
EDITOR = ("editor@storyzenic.com", "Editor!2026")
BD = ("bd@storyzenic.com", "BD!2026")
STRONG_KEY = "Zq7LmW2xRt9VbN4dKc6HyPa1JuGe0sFoTi5A"
_PREFLIGHT_BASE = {
    "POSTGRES_USER": "storyzenic",
    "POSTGRES_PASSWORD": "Owner-Pass_0123456789",
    "APP_DB_PASSWORD": "App-Pass_0123456789x",
    "SECRET_KEY": STRONG_KEY,
    "INTEGRATION_ENCRYPTION_KEY": "Vb3NdKc8HyPq1JuGe5sFoTi2AzXw7LmW9xRt",
    "DEVICE_PUSH_SHARED_SALT": "d" * 20,
    "APP_BASE_URL": "https://app.example.test",
    "PUBLIC_SITE_URL": "https://www.example.test",
}


def _exec(app, sql, params=()):
    with app.app_context():
        with db_cursor(commit=True) as cur:
            cur.execute(sql, params)


def _one(app, sql, params=()):
    with app.app_context():
        return query_one(sql, params)


def _uid(app, creds):
    return _one(app, "SELECT id FROM users WHERE email = %s", (creds[0],))["id"]


def _h(csrf):
    return {"X-CSRF-Token": csrf}


def _now() -> int:
    return int(datetime.now(timezone.utc).timestamp())


def _reject(app, ids):
    ids = [i for i in ids if i]
    if ids:
        _exec(
            app,
            "UPDATE approvals SET status = 'rejected', decision_note = 'r3 test cleanup' WHERE id = ANY(%s) AND status = 'pending'",
            (ids,),
        )


# ---------------------------------------------------------------- R3-A-01


def test_r3_a_01_password_change_does_not_refresh_step_up_without_totp(app):
    owner = app.test_client()
    csrf = login_as(owner, *OWNER)
    setup = owner.post("/api/auth/mfa/setup", headers=_h(csrf), json={"current_password": OWNER[1]})
    assert setup.status_code == 200, setup.get_json()
    secret = setup.get_json()["secret"]
    enabled = owner.post(
        "/api/auth/mfa/enable",
        headers=_h(csrf),
        json={"code": totp_code(secret, for_time=_now() - 30)},
    )
    assert enabled.status_code == 200, enabled.get_json()
    uid = _uid(app, OWNER)
    editor_id = _uid(app, EDITOR)
    _exec(
        app,
        "UPDATE auth_sessions SET step_up_at = NOW() - INTERVAL '2 hours' WHERE user_id = %s AND revoked_at IS NULL",
        (uid,),
    )
    with owner.session_transaction() as sess:
        sess["auth_at"] = 0

    def step_up_status():
        return owner.post(
            f"/admin/api/users/{editor_id}/reset-password",
            headers=_h(csrf),
            json={"temp_password": "short"},
        ).status_code

    assert step_up_status() == 403
    changed = owner.post(
        "/api/auth/change-password",
        headers=_h(csrf),
        json={"current_password": OWNER[1], "new_password": "VaultStep!2026a"},
    )
    assert changed.status_code == 200, changed.get_json()
    assert changed.get_json()["step_up"] is False
    aged = _one(
        app,
        "SELECT step_up_at < NOW() - INTERVAL '30 minutes' AS aged FROM auth_sessions WHERE user_id = %s AND revoked_at IS NULL ORDER BY id DESC LIMIT 1",
        (uid,),
    )
    assert aged["aged"] is True
    assert step_up_status() == 403

    with_code = owner.post(
        "/api/auth/change-password",
        headers=_h(csrf),
        json={"current_password": "VaultStep!2026a", "new_password": "VaultStep!2026b", "code": totp_code(secret)},
    )
    assert with_code.status_code == 200, with_code.get_json()
    assert with_code.get_json()["step_up"] is True
    fresh = _one(
        app,
        "SELECT step_up_at > NOW() - INTERVAL '2 minutes' AS fresh, totp_proven FROM auth_sessions WHERE user_id = %s AND revoked_at IS NULL ORDER BY id DESC LIMIT 1",
        (uid,),
    )
    assert fresh["fresh"] is True and fresh["totp_proven"] is True
    assert step_up_status() == 400


def test_r3_a_01_cookie_timestamp_alone_is_not_a_step_up_proof(app):
    owner = app.test_client()
    csrf = login_as(owner, *OWNER)
    uid = _uid(app, OWNER)
    editor_id = _uid(app, EDITOR)
    with owner.session_transaction() as sess:
        sess["auth_at"] = _now()
    _exec(
        app,
        "UPDATE auth_sessions SET step_up_at = NOW() - INTERVAL '2 hours' WHERE user_id = %s AND revoked_at IS NULL",
        (uid,),
    )
    status = owner.post(
        f"/admin/api/users/{editor_id}/reset-password",
        headers=_h(csrf),
        json={"temp_password": "short"},
    ).status_code
    assert status == 403


# ---------------------------------------------------------------- R3-A-02 / R3-A-07


def test_r3_a_02_settings_approvals_dedupe_conflict_and_reject_stale_apply(app):
    from app.approvals import settings_request_identity

    accounts = app.test_client()
    csrf_a = login_as(accounts, *ACCOUNTS)
    owner = app.test_client()
    csrf_o = login_as(owner, *OWNER)
    body = {"key": "payout_budget_ceiling_percent", "value": {"percent": 11}}
    first = accounts.post("/admin/api/settings", headers=_h(csrf_a), json=body)
    assert first.status_code == 202, first.get_json()
    first_id = first.get_json()["approval_id"]
    again = accounts.post("/admin/api/settings", headers=_h(csrf_a), json=body)
    assert again.status_code == 202 and again.get_json()["approval_id"] == first_id
    stored = _one(app, "SELECT entity_id, request_fingerprint FROM approvals WHERE id = %s", (first_id,))
    expect_id, expect_fp = settings_request_identity("system_setting", {"key": "payout_budget_ceiling_percent"})
    assert stored["entity_id"] == expect_id and stored["request_fingerprint"] == expect_fp
    sql_id = _one(
        app,
        """
        SELECT CASE WHEN n = 0 THEN 1 ELSE n END AS n FROM (
            SELECT (('x' || substr(encode(digest(%s, 'sha256'), 'hex'), 1, 8))::bit(32)::int & 2147483647) AS n
        ) s
        """,
        (expect_fp,),
    )
    assert sql_id["n"] == expect_id
    conflict = owner.post(
        "/admin/api/settings",
        headers=_h(csrf_o),
        json={"key": "payout_budget_ceiling_percent", "value": {"percent": 12}},
    )
    assert conflict.status_code == 409
    replacement = accounts.post(
        "/admin/api/settings",
        headers=_h(csrf_a),
        json={"key": "payout_budget_ceiling_percent", "value": {"percent": 13}},
    )
    assert replacement.status_code == 202
    new_id = replacement.get_json()["approval_id"]
    assert new_id != first_id
    assert _one(app, "SELECT status FROM approvals WHERE id = %s", (first_id,))["status"] == "rejected"

    original = _one(
        app,
        "SELECT value_json FROM module_settings WHERE module_key = 'payroll' AND setting_key = 'festival_bonus_percent'",
    )
    bonus = owner.post("/settings/api/payroll", headers=_h(csrf_o), json={"festival_bonus_percent": 60})
    assert bonus.status_code == 202, bonus.get_json()
    bonus_id = bonus.get_json()["pending_approval_id"]
    assert owner.post(f"/admin/api/approvals/{bonus_id}/decide", headers=_h(csrf_o), json={"decision": "approved"}).status_code == 403
    assert accounts.post(f"/admin/api/approvals/{bonus_id}/decide", headers=_h(csrf_a), json={"decision": "approved"}).status_code == 200
    newer = owner.post("/settings/api/payroll", headers=_h(csrf_o), json={"festival_bonus_percent": 70})
    assert newer.status_code == 202, newer.get_json()
    newer_id = newer.get_json()["pending_approval_id"]
    assert accounts.post(f"/admin/api/approvals/{newer_id}/decide", headers=_h(csrf_a), json={"decision": "approved"}).status_code == 200
    src = _one(
        app,
        "SELECT entity_id, request_fingerprint, creator_id FROM approvals WHERE id = %s",
        (bonus_id,),
    )
    with app.app_context():
        with db_cursor(commit=True) as cur:
            cur.execute(
                """
                INSERT INTO approvals (
                    entity_type, entity_id, action_type, payload_json, reason, creator_id, status,
                    created_at, expires_at, request_fingerprint, payload_digest
                )
                VALUES (
                    'module_settings', %s, 'setting_change', %s, 'stale festival bonus', %s, 'pending',
                    NOW() - INTERVAL '3 days', NOW() + INTERVAL '7 days', %s, 'stale-digest'
                )
                RETURNING id
                """,
                (
                    src["entity_id"],
                    Jsonb({"module_key": "payroll", "settings": {"festival_bonus_percent": 55}}),
                    src["creator_id"],
                    src["request_fingerprint"],
                ),
            )
            stale_id = cur.fetchone()["id"]
    decided = accounts.post(
        f"/admin/api/approvals/{stale_id}/decide",
        headers=_h(csrf_a),
        json={"decision": "approved"},
    )
    assert decided.status_code == 400 and "stale" in decided.get_json()["error"]
    _reject(app, [new_id, stale_id])
    if original:
        _exec(
            app,
            "UPDATE module_settings SET value_json = %s WHERE module_key = 'payroll' AND setting_key = 'festival_bonus_percent'",
            (Jsonb(original["value_json"]),),
        )
    else:
        _exec(
            app,
            "DELETE FROM module_settings WHERE module_key = 'payroll' AND setting_key = 'festival_bonus_percent'",
        )


def test_r3_a_02_pending_settings_requests_are_capped_per_user(app):
    from app.approvals import SETTINGS_PENDING_CAP, PendingApprovalConflict, create_approval_request

    uid = _uid(app, ACCOUNTS)
    already = _one(
        app,
        """
        SELECT COUNT(*) AS c FROM approvals
        WHERE creator_id = %s AND status = 'pending' AND entity_type IN ('system_setting', 'module_settings')
        """,
        (uid,),
    )["c"]
    ids = []
    with app.app_context():
        for i in range(max(0, SETTINGS_PENDING_CAP - int(already))):
            ids.append(
                create_approval_request(
                    entity_type="module_settings",
                    entity_id=None,
                    action_type="setting_change",
                    payload={"module_key": "accounting", "settings": {f"r3_cap_{i}": i}},
                    reason=f"cap {i}",
                    creator_id=uid,
                )
            )
        try:
            create_approval_request(
                entity_type="module_settings",
                entity_id=None,
                action_type="setting_change",
                payload={"module_key": "accounting", "settings": {"r3_cap_over": 1}},
                reason="over cap",
                creator_id=uid,
            )
            raised = False
        except PendingApprovalConflict:
            raised = True
    assert raised
    _reject(app, ids)


def test_r3_a_07_concurrent_different_settings_payloads_do_not_both_succeed(app):
    from app.approvals import PendingApprovalConflict, create_approval_request

    owner_id = _uid(app, OWNER)
    accounts_id = _uid(app, ACCOUNTS)
    barrier = threading.Barrier(2)
    results = []

    def worker(uid, percent):
        try:
            with app.app_context():
                barrier.wait(timeout=5)
                try:
                    aid = create_approval_request(
                        entity_type="system_setting",
                        entity_id=None,
                        action_type="setting_change",
                        payload={"key": "r3_race_marker", "value": {"percent": percent}},
                        reason=f"race {percent}",
                        creator_id=uid,
                    )
                    results.append(("ok", aid))
                except PendingApprovalConflict as exc:
                    results.append(("conflict", exc.approval_id))
        except Exception as exc:  # pragma: no cover - failure path asserted below
            results.append(("error", repr(exc)))

    threads = [threading.Thread(target=worker, args=args) for args in ((owner_id, 4), (accounts_id, 5))]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=15)
    assert all(item[0] != "error" for item in results), results
    assert sorted(item[0] for item in results) == ["conflict", "ok"]
    pending = _one(
        app,
        """
        SELECT COUNT(*) AS c FROM approvals
        WHERE status = 'pending' AND entity_type = 'system_setting'
          AND request_fingerprint = %s
        """,
        ("sys:r3_race_marker",),
    )
    assert pending["c"] == 1
    _reject(app, [item[1] for item in results])


# ---------------------------------------------------------------- R3-A-03


def test_r3_a_03_vault_key_strength_rejects_weak_fernet_keys():
    from app.crypto_vault import vault_key_is_strong
    from scripts.preflight_env import check_environment

    zero = base64.urlsafe_b64encode(b"\x00" * 32).decode()
    repeated = base64.urlsafe_b64encode(b"password" * 4).decode()
    assert not vault_key_is_strong(zero)
    assert not vault_key_is_strong(repeated)
    assert vault_key_is_strong(Fernet.generate_key().decode())
    problems = " ".join(check_environment({**_PREFLIGHT_BASE, "INTEGRATION_ENCRYPTION_KEY": zero}))
    assert "INTEGRATION_ENCRYPTION_KEY" in problems and "entropy" in problems


# ---------------------------------------------------------------- R3-A-04


def test_r3_a_04_cancel_scrubs_bank_ciphertext(app):
    from app.approvals import cancel_approval, create_approval_request

    uid = _uid(app, OWNER)
    emp = _one(app, "SELECT id FROM employees ORDER BY id LIMIT 1")
    with app.app_context():
        approval_id = create_approval_request(
            entity_type="employee_bank",
            entity_id=emp["id"],
            action_type="bank_detail_update",
            payload={"bank_account_number": "9988776655", "bank_name": "Test Bank"},
            reason="r3 cancel scrub",
            creator_id=uid,
        )
    pending = _one(app, "SELECT payload_json FROM approvals WHERE id = %s", (approval_id,))
    assert "bank_account_number" in pending["payload_json"]
    assert str(pending["payload_json"]["bank_account_number"]).startswith("enc:v1:")
    with app.app_context():
        cancel_approval(approval_id, uid, "withdrawn")
    cancelled = _one(app, "SELECT status, payload_json FROM approvals WHERE id = %s", (approval_id,))
    assert cancelled["status"] == "cancelled"
    assert "bank_account_number" not in cancelled["payload_json"]
    assert cancelled["payload_json"].get("bank_name") == "Test Bank"


# ---------------------------------------------------------------- R3-A-05


def test_r3_a_05_reencrypt_binds_totp_and_rewrites_approval_ciphertext(app, test_db_url, monkeypatch):
    import psycopg
    from psycopg.rows import dict_row

    from app import crypto_vault as cv
    from scripts.reencrypt_vault import primary_only, process

    old_key = "Vb3NdKc8HyPq1JuGe5sFoTi2AzXw7LmW9xRt"
    uid = _uid(app, EDITOR)
    monkeypatch.setenv("INTEGRATION_ENCRYPTION_KEY", STRONG_KEY)
    monkeypatch.delenv("INTEGRATION_ENCRYPTION_PREVIOUS_KEYS", raising=False)
    monkeypatch.delenv("INTEGRATION_ENCRYPTION_SALT", raising=False)
    monkeypatch.delenv("INTEGRATION_ENCRYPTION_DROP_LEGACY", raising=False)
    unbound = cv.encrypt_credentials({"secret": "JBSWY3DPEHPK3PXP"}, purpose=cv.PURPOSE_TOTP)
    _exec(app, "UPDATE users SET totp_secret_encrypted = %s WHERE id = %s", (unbound, uid))
    monkeypatch.setenv("INTEGRATION_ENCRYPTION_KEY", old_key)
    legacy_bank = cv.encrypt_sensitive_field("5544332211", force=True)
    monkeypatch.setenv("INTEGRATION_ENCRYPTION_KEY", STRONG_KEY)
    monkeypatch.setenv("INTEGRATION_ENCRYPTION_PREVIOUS_KEYS", old_key)
    with app.app_context():
        with db_cursor(commit=True) as cur:
            cur.execute(
                """
                INSERT INTO approvals (entity_type, entity_id, action_type, payload_json, reason, creator_id, payload_digest)
                VALUES ('employee_bank', 1, 'bank_detail_update', %s, 'legacy cipher', %s, 'r3-a-05')
                RETURNING id
                """,
                (Jsonb({"bank_account_number": legacy_bank, "bank_name": "Legacy"}), uid),
            )
            approval_id = cur.fetchone()["id"]
    with psycopg.connect(test_db_url, row_factory=dict_row) as conn:
        orig_ic = [(r["provider"], r["credentials_encrypted"]) for r in conn.execute("SELECT provider, credentials_encrypted FROM integration_connections")]
        try:
            dry = process(conn, apply=False)
            assert dry["users.totp_secret_encrypted"]["fallback"] >= 1
            assert dry["users.totp_secret_encrypted"]["rewritten"] == 0
            assert dry["approvals.payload_json"]["fallback"] >= 1
            done = process(conn, apply=True)
            conn.commit()
            assert done["users.totp_secret_encrypted"]["rewritten"] >= 1
            assert done["approvals.payload_json"]["rewritten"] >= 1
            stored = _one(app, "SELECT totp_secret_encrypted AS t FROM users WHERE id = %s", (uid,))["t"]
            plain = json.loads(primary_only(cv.PURPOSE_TOTP).decrypt(stored.encode("utf-8")))
            assert plain["secret"] == "JBSWY3DPEHPK3PXP" and plain["uid"] == str(uid)
            payload = _one(app, "SELECT payload_json FROM approvals WHERE id = %s", (approval_id,))["payload_json"]
            bank = payload["bank_account_number"]
            assert bank.startswith("enc:v1:")
            clear = primary_only(cv.PURPOSE_BANK_PII).decrypt(bank[len("enc:v1:"):].encode("utf-8")).decode()
            assert clear == "5544332211"
        finally:
            for prov, creds in orig_ic:
                conn.execute("UPDATE integration_connections SET credentials_encrypted = %s WHERE provider = %s", (creds, prov))
            conn.commit()
            _exec(app, "UPDATE approvals SET status = 'rejected' WHERE id = %s", (approval_id,))


# ---------------------------------------------------------------- R3-A-06


def test_r3_a_06_throttled_login_still_runs_password_verification(app, monkeypatch):
    from app import auth

    calls = []

    def spy(password_hash, password):
        calls.append(password_hash)
        return False

    monkeypatch.setattr(auth, "verify_password", spy)
    app.config["DISABLE_IP_RATE_LIMIT"] = False
    client = app.test_client()
    try:
        _exec(app, "DELETE FROM login_attempts")

        def attempt(email, ip):
            page = client.get("/login", environ_base={"REMOTE_ADDR": ip})
            csrf = get_csrf_from_html(page.get_data(as_text=True))
            return client.post(
                "/login",
                data={"email": email, "password": "wrong-password", "csrf_token": csrf},
                environ_base={"REMOTE_ADDR": ip},
            )

        for email, base in ((EDITOR[0], 1), ("nobody-r3@example.com", 40)):
            calls.clear()
            for n in range(15):
                attempt(email, f"198.51.100.{base + n}")
            before = len(calls)
            blocked = attempt(email, f"198.51.100.{base + 20}")
            assert blocked.status_code == 401
            assert "Invalid email or password." in blocked.get_data(as_text=True)
            assert len(calls) == before + 1
    finally:
        app.config["DISABLE_IP_RATE_LIMIT"] = True
        _exec(app, "DELETE FROM login_attempts")
        _exec(app, "DELETE FROM notifications WHERE title = 'Sign-in attempts throttled'")


# ---------------------------------------------------------------- R3-A-08


def test_r3_a_08_dashboard_hides_production_mix_without_permission(app):
    bd = app.test_client()
    login_as(bd, *BD)
    bd_html = bd.get("/").get_data(as_text=True)
    assert "Utilization:" not in bd_html
    assert 'id="cc-stage-chart"' not in bd_html
    assert "var stageMap = {}" in bd_html

    pm = app.test_client()
    login_as(pm, "pm@storyzenic.com", "PM!2026")
    pm_html = pm.get("/").get_data(as_text=True)
    assert "Utilization:" in pm_html
    assert 'id="cc-stage-chart"' in pm_html
    if _one(app, "SELECT COUNT(*) AS c FROM deliverables")["c"]:
        assert "var stageMap = {}" not in pm_html


# ---------------------------------------------------------------- R3-A-09


def test_r3_a_09_links_reject_private_answers_rebinding_names_and_an_empty_allow_list(app, monkeypatch):
    from app.safe_input import safe_http_url, validate_asset_link
    from app.settings_engine import FINANCIAL_MODULE_SETTINGS, IMMEDIATE_MODULE_SETTINGS
    from app.utils import is_valid_external_link, lookup_host_addresses

    def answers(host):
        if host == "rebind.example":
            return ["10.1.2.3", "8.8.8.8"]
        if host == "missing.example":
            return None
        return ["8.8.8.8"]

    monkeypatch.setattr("app.utils.resolve_host_addresses", answers)
    assert is_valid_external_link("https://rebind.example/x") is False
    assert is_valid_external_link("https://missing.example/x") is False
    assert is_valid_external_link("https://127.0.0.1.nip.io/x") is False
    assert is_valid_external_link("https://drive.google.com/x", []) is False
    assert is_valid_external_link("https://drive.google.com/x", ["drive.google.com"]) is True
    assert safe_http_url("https://127.0.0.1/x") == ""
    assert safe_http_url("https://169.254.169.254/") == ""
    assert ("production", "allowed_link_domains") in FINANCIAL_MODULE_SETTINGS
    assert ("production", "allowed_link_domains") not in IMMEDIATE_MODULE_SETTINGS

    def fake_getaddrinfo(host, port, *args, **kwargs):
        assert host == "rebind.test"
        return [(2, 1, 6, "", ("127.0.0.1", port))]

    import socket

    real_getaddrinfo = socket.getaddrinfo
    monkeypatch.setattr(socket, "getaddrinfo", fake_getaddrinfo)
    try:
        assert lookup_host_addresses("rebind.test") == ["127.0.0.1"]
    finally:
        monkeypatch.setattr(socket, "getaddrinfo", real_getaddrinfo)

    _exec(
        app,
        """
        INSERT INTO module_settings (module_key, setting_key, value_json)
        VALUES ('production', 'allowed_link_domains', '[]'::jsonb)
        ON CONFLICT (module_key, setting_key) DO UPDATE SET value_json = EXCLUDED.value_json
        """,
    )
    try:
        with app.app_context():
            assert validate_asset_link("https://drive.google.com/file/abc") == ""
    finally:
        _exec(
            app,
            "DELETE FROM module_settings WHERE module_key = 'production' AND setting_key = 'allowed_link_domains'",
        )
    owner = app.test_client()
    csrf = login_as(owner, *OWNER)
    queued = owner.post(
        "/settings/api/production",
        headers=_h(csrf),
        json={"allowed_link_domains": ["vimeo.com"]},
    )
    assert queued.status_code == 202, queued.get_json()
    _reject(app, [queued.get_json().get("pending_approval_id")])


# ---------------------------------------------------------------- R3-A-10


def test_r3_a_10_shared_throttle_is_atomic_and_fails_closed(app, monkeypatch):
    from app.throttle import SharedFailureThrottle

    throttle = SharedFailureThrottle("r3a10", max_failures=3, window_seconds=300)
    throttle.reset()
    barrier = threading.Barrier(8)
    errors = []

    def hit():
        try:
            barrier.wait(timeout=5)
            throttle.record_failure("203.0.113.10")
        except Exception as exc:  # pragma: no cover
            errors.append(repr(exc))

    threads = [threading.Thread(target=hit) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=15)
    assert errors == []
    assert throttle.blocked("203.0.113.10") is True
    stored = _one(
        app,
        "SELECT COUNT(*) AS c FROM rate_limit_events WHERE bucket = %s",
        ("thr:r3a10:203.0.113.10",),
    )
    assert stored["c"] == 3
    throttle.reset()

    def broken():
        raise RuntimeError("rate limit store unavailable")

    monkeypatch.setattr("app.db.get_pool", broken)
    down = SharedFailureThrottle("r3a10-down", max_failures=4, window_seconds=60)
    assert down.blocked("198.51.100.9") is True
    assert down.record_failure("198.51.100.9") == 4


# ---------------------------------------------------------------- R3-A-11


def test_r3_a_11_preflight_requires_https_site_urls_even_without_app_domain():
    from app.site_urls import site_url_problems
    from scripts.preflight_env import check_environment

    assert check_environment(_PREFLIGHT_BASE) == []
    omitted = {k: v for k, v in _PREFLIGHT_BASE.items() if k not in ("APP_BASE_URL", "PUBLIC_SITE_URL")}
    problems = check_environment(omitted)
    assert any(p.startswith("APP_BASE_URL must be set") for p in problems)
    assert any(p.startswith("PUBLIC_SITE_URL must be set") for p in problems)
    assert site_url_problems(omitted) == [p for p in problems if p.startswith(("APP_BASE_URL", "PUBLIC_SITE_URL"))]
