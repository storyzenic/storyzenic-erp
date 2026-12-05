"""Regression tests for Batch 5 fixes (P1-1, P1-13, P1-14, ZKTeco-Pulse webhook, sync_agent watermark)."""
from __future__ import annotations

import hashlib
import hmac
import json
import time
from datetime import datetime, timezone
from urllib.parse import urlencode

from app.adapters import GoogleDriveAdapter, process_queued_integration_events, record_integration_event, upsert_connection
from app.db import db_cursor, query_one
from app.mcp_server import generate_mcp_token
from tests.conftest import login_as


def test_p1_1_production_and_accounting_pagination_bounded(app, client):
    login_as(client, "owner@storyzenic.com", "StoryZenic!2026")

    for path in (
        "/production?page=1&per_page=10",
        "/production?page=not-a-number&per_page=999999",
        "/accounting?page=1&per_page=10",
        "/accounting?page=-5&per_page=999999",
    ):
        r = client.get(path)
        assert r.status_code == 200


def test_p1_13_outbox_backoff_dead_letter_slack_form_and_mcp_protocol(app, client, monkeypatch):
    import app.adapters as adapters_mod

    with app.app_context():
        # 1. Google Drive adapter reports honest 'simulated' status rather than fake live provision
        upsert_connection("google_drive", True, True, {}, {"folder_id": "root"}, None)
        gd = GoogleDriveAdapter.ensure_client_folder("Acme", "Cut 1")
        assert gd["enabled"] is True
        assert gd["simulated"] is True
        assert gd["status"] == "simulated"

        # 2. Outbox dispatcher retries with exponential backoff and moves to dead_letter after 5 failures
        upsert_connection(
            "slack",
            True,
            False,
            {},
            {"webhook_url": "https://hooks.slack.com/services/T000/B000/SECRET123"},
            None,
        )
        with db_cursor(commit=True) as cur:
            cur.execute("DELETE FROM integration_events WHERE idempotency_key = 'batch5-backoff-test'")
        ev_id = record_integration_event(
            "slack",
            "message",
            {"text": "Outbox retry check"},
            idempotency_key="batch5-backoff-test",
            status="queued",
        )
        assert ev_id is not None

        def fail_http(*args, **kwargs):
            return 502, b"Bad Gateway"

        monkeypatch.setattr(adapters_mod, "safe_http_request", fail_http)

        for expected_attempt in range(1, 6):
            with db_cursor(commit=True) as cur:
                cur.execute("UPDATE integration_events SET next_retry_at = NULL WHERE id = %s", (ev_id,))
            process_queued_integration_events()
            row = query_one("SELECT status, retry_count, next_retry_at, error_message FROM integration_events WHERE id = %s", (ev_id,))
            assert row["retry_count"] == expected_attempt
            assert "502" in row["error_message"]
            if expected_attempt < 5:
                assert row["status"] == "queued"
                assert row["next_retry_at"] is not None
            else:
                assert row["status"] == "dead_letter"

        # 3. Slack interactive form-urlencoded payload supported & HMAC verified
        pm = query_one("SELECT id FROM users WHERE email = 'pm@storyzenic.com'")
        with db_cursor(commit=True) as cur:
            cur.execute(
                """
                INSERT INTO slack_user_links (user_id, slack_user_id, is_active)
                VALUES (%s, 'U_BATCH5_PM', TRUE)
                ON CONFLICT (user_id) DO UPDATE SET slack_user_id = EXCLUDED.slack_user_id, is_active = TRUE
                """,
                (pm["id"],),
            )

    monkeypatch.setenv("SLACK_SIGNING_SECRET", "batch5-slack-secret")
    ts = str(int(time.time()))
    form_body = urlencode({"payload": json.dumps({"action": "sla_status", "user": {"id": "U_BATCH5_PM"}})}).encode("utf-8")
    sig = "v0=" + hmac.new(b"batch5-slack-secret", f"v0:{ts}:{form_body.decode()}".encode("utf-8"), hashlib.sha256).hexdigest()
    r_sl = client.post(
        "/api/v1/webhooks/slack/actions",
        data=form_body,
        content_type="application/x-www-form-urlencoded",
        headers={"X-Slack-Request-Timestamp": ts, "X-Slack-Signature": sig},
    )
    assert r_sl.status_code == 200
    assert r_sl.get_json()["ok"] is True

    # 4. MCP notifications/initialized returns 204 and tools/call emits standard text JSON + structuredContent
    with app.app_context():
        owner = query_one("SELECT id FROM users WHERE email = 'owner@storyzenic.com'")
        raw_tok, pref, tok_hash = generate_mcp_token()
        with db_cursor(commit=True) as cur:
            cur.execute("DELETE FROM slack_user_links WHERE slack_user_id = 'U_BATCH5_PM'")
            cur.execute(
                "INSERT INTO mcp_tokens (label, user_id, token_prefix, token_hash, allowed_tools, created_by) VALUES ('Batch5MCP', %s, %s, %s, ARRAY['get_trial_balance'], %s)",
                (owner["id"], pref, tok_hash, owner["id"]),
            )
    r_notif = client.post(
        "/api/v1/mcp",
        headers={"Authorization": f"Bearer {raw_tok}"},
        json={"jsonrpc": "2.0", "method": "notifications/initialized"},
    )
    assert r_notif.status_code == 204

    r_call = client.post(
        "/api/v1/mcp",
        headers={"Authorization": f"Bearer {raw_tok}"},
        json={"jsonrpc": "2.0", "id": 99, "method": "tools/call", "params": {"name": "get_trial_balance", "arguments": {}}},
    )
    assert r_call.status_code == 200
    res = r_call.get_json()["result"]
    assert res["content"][0]["type"] == "text"
    parsed_text = json.loads(res["content"][0]["text"])
    assert parsed_text["difference"] == "0.00"
    assert res["structuredContent"]["difference"] == "0.00"


def test_p1_14_validation_returns_400_on_bad_types_dates_fks_and_module_settings(app, client):
    csrf_own = login_as(client, "owner@storyzenic.com", "StoryZenic!2026")
    with app.app_context():
        cl = query_one("SELECT id FROM clients ORDER BY id LIMIT 1")

    # Malformed Decimal must return 400 JSON, never 500
    r_bad_dec = client.post(
        "/accounting/api/invoices",
        headers={"X-CSRF-Token": csrf_own},
        json={"client_id": cl["id"], "currency": "BDT", "total_amount": "not-a-number"},
    )
    assert r_bad_dec.status_code == 400

    # Invalid week_start must return 400
    r_bad_week = client.get("/capacity/api/suggest?week_start=2026-99-99")
    assert r_bad_week.status_code == 400

    # Non-integer FK / missing asset handled cleanly
    r_bad_emp = client.post(
        "/assets/api/hardware/1/assign",
        headers={"X-CSRF-Token": csrf_own},
        json={"action": "handover", "employee_id": "abc"},
    )
    assert r_bad_emp.status_code == 400

    # Bad module_settings type & unknown key rejected 400
    r_bad_set = client.post(
        "/settings/api/production",
        headers={"X-CSRF-Token": csrf_own},
        json={"sla_warning_percent": "eighty"},
    )
    assert r_bad_set.status_code == 400

    r_bad_key = client.post(
        "/settings/api/production",
        headers={"X-CSRF-Token": csrf_own},
        json={"nonexistent_key": 123},
    )
    assert r_bad_key.status_code == 400


def test_zkteco_pulse_webhook_and_sync_agent_watermark(app, client, monkeypatch, tmp_path):
    monkeypatch.setenv("ZKTECO_PULSE_WEBHOOK_SECRET", "pulse-shared-secret")

    payload = json.dumps(
        {
            "event": "attendance.punches_synced",
            "synced_at": "2026-11-19T11:00:00",
            "count": 2,
            "punches": [
                {"badge_number": "100", "punch_time": "2026-11-19 10:05:00", "punch_state": 0, "source": "zkteco_pulse"},
                {"badge_number": "100", "punch_time": "2026-11-19 19:15:00", "punch_state": 1, "source": "zkteco_pulse"},
            ],
        }
    ).encode("utf-8")

    # Missing signature must fail closed 401
    assert client.post("/api/v1/webhooks/zkteco-pulse", data=payload, content_type="application/json").status_code == 401

    sig = "sha256=" + hmac.new(b"pulse-shared-secret", payload, hashlib.sha256).hexdigest()
    r_ok = client.post(
        "/api/v1/webhooks/zkteco-pulse",
        data=payload,
        content_type="application/json",
        headers={"X-ZKTeco-Signature": sig},
    )
    assert r_ok.status_code == 200
    assert r_ok.get_json()["inserted"] >= 2

    # sync_agent watermark must advance to max punch timestamp rather than wall-clock now()
    import sync_agent.agent as ag

    monkeypatch.setattr(ag, "QUEUE_FILE", tmp_path / "queue.json")
    monkeypatch.setattr(ag, "STATE_FILE", tmp_path / "state.json")
    monkeypatch.setattr(
        ag,
        "pull_punches_from_k40",
        lambda *a, **kw: {
            "punches": [
                {"device_user_id": "100", "punch_time_utc": "2026-11-10T04:00:00+00:00", "punch_time_local": "2026-11-10T10:00:00"}
            ],
            "clock_drift_seconds": 0,
            "record_count": 1,
        },
    )
    monkeypatch.setattr(ag, "push_to_erp", lambda *a, **kw: {"ok": True, "inserted": 1})
    res = ag.run_sync_cycle("http://localhost:5050", "dev-tok", mock=False)
    assert res["ok"] is True
    assert ag.load_since_utc() == datetime(2026, 11, 10, 4, 0, tzinfo=timezone.utc)
