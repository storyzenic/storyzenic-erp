"""Regression tests for Batch 3 audit fixes (P0-5, P0-7, P0-9, P1-2, P1-7)."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import json
import time

import pytest

from app import adapters
from app.adapters import (
    WebsiteBridgeAdapter,
    is_safe_outbound_url,
    refresh_expiring_oauth_tokens,
    safe_http_request,
    upsert_connection,
)
from app.audit import push_notification
from app.automation_engine import execute_automation_run
from app.crypto_vault import decrypt_credentials
from app.db import db_cursor, query_one
from tests.conftest import login_as


def test_db_cursor_savepoints_preserve_atomicity_and_utc_timezone(app):
    marker_title = "ATOMIC_ROLLBACK_MARKER_B3"
    marker_notif = "ATOMIC_NESTED_COMMIT_TRAP_B3"

    with app.app_context():
        # Session TimeZone must be forced to UTC regardless of Postgres host OS timezone
        tz_row = query_one("SHOW TIME ZONE")
        assert tz_row["TimeZone"] == "UTC"

        # DB-defaulted TIMESTAMPTZ must be aligned with Python UTC within 60s (not 6h off!)
        now_py = datetime.now(timezone.utc)
        with db_cursor(commit=True) as cur:
            cur.execute(
                "INSERT INTO notifications (title, body, severity) VALUES ('TZ Check B3', 'utc check', 'info') RETURNING created_at"
            )
            created_at = cur.fetchone()["created_at"]
        assert abs((created_at - now_py).total_seconds()) < 60

        # Nested commit=True helper inside failing outer transaction MUST NOT persist partial writes
        with pytest.raises(RuntimeError, match="boom"):
            with db_cursor(commit=True) as cur:
                cur.execute(
                    "INSERT INTO notifications (title, body, severity) VALUES (%s, 'outer', 'info')",
                    (marker_title,),
                )
                push_notification(title=marker_notif, body="inner commit=True trap", commit=True)
                raise RuntimeError("boom")

        assert query_one("SELECT id FROM notifications WHERE title = %s", (marker_title,)) is None
        assert query_one("SELECT id FROM notifications WHERE title = %s", (marker_notif,)) is None


def test_live_oauth_callback_and_refresh_use_real_exchange(app, client, monkeypatch):
    csrf = login_as(client, "owner@storyzenic.com", "StoryZenic!2026")
    monkeypatch.setenv("ALLOW_MOCK_OAUTH", "false")

    with app.app_context():
        upsert_connection(
            provider="slack",
            is_enabled=False,
            sandbox_mode=False,
            config_json={"client_id": "cid-live-123"},
            new_secrets={"client_secret": "csec-live-456"},
            user_id=1,
        )
        with db_cursor(commit=True) as cur:
            cur.execute(
                "INSERT INTO oauth_states (state, provider, user_id, code_verifier) VALUES ('st_live_b3', 'slack', 1, 'ver_b3')"
            )

    called_urls: list[str] = []

    def fake_safe_http_request(url, method="POST", data=None, headers=None, timeout=10):
        called_urls.append(url)
        body = data.decode("utf-8")
        if "grant_type=authorization_code" in body:
            return 200, json.dumps({
                "access_token": "xoxb-real-exchanged-token",
                "refresh_token": "xoxr-real-refresh-token",
                "expires_in": 7200,
                "scope": "chat:write",
            }).encode("utf-8")
        return 200, json.dumps({
            "access_token": "xoxb-refreshed-live-token",
            "expires_in": 3600,
        }).encode("utf-8")

    monkeypatch.setattr(adapters, "safe_http_request", fake_safe_http_request)

    # szcode_ synthetic mock code rejected when ALLOW_MOCK_OAUTH=false without real secret exchange match?
    # Valid external authorization code MUST call exchange_oauth_code and NOT mint szoauth_*
    r_cb = client.get("/integrations/oauth/slack/callback?code=real_auth_code_999&state=st_live_b3")
    assert r_cb.status_code == 302
    assert called_urls and "slack.com/api/oauth.v2.access" in called_urls[0]

    with app.app_context():
        conn = query_one("SELECT credentials_encrypted, sandbox_mode, last_health_status FROM integration_connections WHERE provider = 'slack'")
        sec = decrypt_credentials(conn["credentials_encrypted"])
        assert conn["sandbox_mode"] is False
        assert conn["last_health_status"] == "healthy"
        assert sec["access_token"] == "xoxb-real-exchanged-token"

        # Expire token and verify live refresh calls refresh_oauth_token
        with db_cursor(commit=True) as cur:
            cur.execute("UPDATE integration_connections SET token_expires_at = %s WHERE provider = 'slack'", (datetime.now(timezone.utc) + timedelta(minutes=2),))
        assert refresh_expiring_oauth_tokens() >= 1
        conn2 = query_one("SELECT credentials_encrypted FROM integration_connections WHERE provider = 'slack'")
        assert decrypt_credentials(conn2["credentials_encrypted"])["access_token"] == "xoxb-refreshed-live-token"


def test_ssrf_guards_block_internal_urls_redirects_and_automation_hooks(app, monkeypatch):
    for bad in (
        "http://127.0.0.1:5000/admin",
        "http://169.254.169.254/latest/meta-data/",
        "http://10.0.0.1/internal",
        "http://0.0.0.0/",
        "http://[::ffff:127.0.0.1]/admin",
        "ftp://example.com/file",
        "https://user:pass@example.com/hook",
    ):
        assert is_safe_outbound_url(bad) is False

    # HTTP redirect responses must be rejected inside safe_http_request
    class FakeResp:
        status = 302
        def read(self):
            return b""

    class FakeConn:
        def __init__(self, *a, **kw):
            pass
        def request(self, *a, **kw):
            pass
        def getresponse(self):
            return FakeResp()
        def close(self):
            pass

    with monkeypatch.context() as mp:
        mp.setattr(adapters, "_resolve_and_validate_url", lambda u: ("https", "example.com", 443, "93.184.216.34", "/hook|example.com"))
        mp.setattr(adapters, "_PinnedHTTPSConnection", FakeConn)
        with pytest.raises(ValueError, match="redirects are disabled"):
            safe_http_request("https://example.com/hook")

    # Vercel deploy hook with SSRF URL blocked cleanly when non-sandbox & non-testing
    with app.app_context():
        upsert_connection(
            provider="vercel",
            is_enabled=True,
            sandbox_mode=False,
            config_json={},
            new_secrets={"deploy_hook_url": "http://169.254.169.254/latest/meta-data/"},
            user_id=1,
        )
        monkeypatch.setattr(adapters, "_is_testing", lambda: False)
        res_v = WebsiteBridgeAdapter.trigger_vercel_deploy("SSRF probe")
        assert res_v["ok"] is False and res_v["status"] == "blocked"

        # Automation webhook with live_http + metadata URL rejected during worker run
        with db_cursor(commit=True) as cur:
            cur.execute(
                """
                INSERT INTO automation_rules (name, trigger_event, action_type, action_config_json, is_enabled)
                VALUES ('SSRF Hook B3', 'lead.created', 'webhook_post', %s::jsonb, TRUE)
                RETURNING id
                """,
                (json.dumps({"url": "http://169.254.169.254/latest/meta-data/", "live_http": True}),),
            )
            rid = cur.fetchone()["id"]
            cur.execute(
                "INSERT INTO automation_runs (rule_id, trigger_event, payload_json, status) VALUES (%s, 'lead.created', '{}'::jsonb, 'queued') RETURNING id",
                (rid,),
            )
            run_id = cur.fetchone()["id"]
        out = execute_automation_run(run_id, allow_live_http=True)
        assert out["ok"] is False
        assert "unsafe" in out["error"].lower()


def test_review_webhook_rejects_body_only_hmac_and_missing_event_id(app, client, monkeypatch):
    monkeypatch.setenv("FRAMEIO_WEBHOOK_SECRET", "review-secret-b3")
    with app.app_context():
        deliv = query_one("SELECT id FROM deliverables ORDER BY id LIMIT 1")

    payload_no_evt = json.dumps({"deliverable_id": deliv["id"], "comment": "No event id"}).encode("utf-8")
    ts = str(int(time.time()))

    # 1. Body-only HMAC (missing timestamp binding) MUST be rejected 401
    sig_body_only = hmac.new(b"review-secret-b3", payload_no_evt, hashlib.sha256).hexdigest()
    assert client.post(
        "/api/v1/webhooks/review",
        data=payload_no_evt,
        content_type="application/json",
        headers={"X-Review-Timestamp": ts, "X-Review-Signature": sig_body_only},
    ).status_code == 401

    # 2. Properly timestamp-bound signature WITHOUT event_id MUST be rejected 400
    sig_bound = hmac.new(b"review-secret-b3", ts.encode("utf-8") + b"." + payload_no_evt, hashlib.sha256).hexdigest()
    assert client.post(
        "/api/v1/webhooks/review",
        data=payload_no_evt,
        content_type="application/json",
        headers={"X-Review-Timestamp": ts, "X-Review-Signature": sig_bound},
    ).status_code == 400
