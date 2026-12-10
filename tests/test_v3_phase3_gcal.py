"""ERP v3 Phase 3: Google Calendar watch webhooks, encrypted syncToken, 410 resync, Calendly dedupe, privacy & workload."""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from app.calendar_sync import (
    _decrypt_sync_token,
    push_meeting_to_google_calendar,
    renew_expiring_watch_channels,
    sync_google_channel_incremental,
)
from app.blueprints.calendar_mod import collect_unified_events
from app.db import db_cursor, query_one
from app.utils import DHAKA_TZ, utc_now
from tests.conftest import login_as

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "scheduling"


@pytest.fixture(autouse=True)
def _block_outbound_http(monkeypatch):
    import urllib.request

    def _no_http(*_args, **_kwargs):
        raise AssertionError("Phase 3 Google tests must never make real HTTP requests")

    monkeypatch.setattr(urllib.request, "urlopen", _no_http)


def test_gcal_push_webhook_auth_encrypted_sync_token_410_resync_and_dedupe(app, client):
    raw_token = "gcal-secret-channel-tok-123"
    token_hash = hashlib.sha256(raw_token.encode("utf-8")).hexdigest()
    channel_id = "sz-gcal-test-ch-1"

    with app.app_context():
        owner = query_one("SELECT id FROM users WHERE email = 'owner@storyzenic.com'")
        # Seed a Calendly meeting matching gcal_sync_410_and_calendly_match.json for dedupe verification
        with db_cursor(commit=True) as cur:
            cur.execute(
                """
                INSERT INTO integration_connections (provider, display_name, category, is_enabled, sandbox_mode, config_json)
                VALUES ('google_calendar', 'Google Calendar', 'email', TRUE, TRUE, '{"calendar_visibility":"restricted"}'::jsonb)
                ON CONFLICT (provider) DO UPDATE SET is_enabled = TRUE, sandbox_mode = TRUE, config_json = EXCLUDED.config_json
                """
            )
            cur.execute(
                """
                INSERT INTO meetings (provider, external_uri, title, event_type_name, starts_at, ends_at, status, host_user_id)
                VALUES ('calendly', 'https://api.calendly.com/scheduled_events/evt-cal-1001',
                        'Discovery Call: Maya Rahman', 'Discovery Call',
                        '2026-10-20T09:00:00+00'::timestamptz, '2026-10-20T09:30:00+00'::timestamptz, 'scheduled', %s)
                ON CONFLICT (provider, external_uri) DO UPDATE SET starts_at = EXCLUDED.starts_at
                """,
                (owner["id"],),
            )
            cur.execute(
                """
                INSERT INTO calendar_watch_channels (user_id, provider, calendar_id, channel_id, resource_id, token_hash, expires_at, is_active)
                VALUES (%s, 'google_calendar', 'primary', %s, 'res-1', %s, NOW() + INTERVAL '5 days', TRUE)
                ON CONFLICT (channel_id) DO UPDATE SET token_hash = EXCLUDED.token_hash, is_active = TRUE
                """,
                (owner["id"], channel_id, token_hash),
            )

    # 1. Invalid / missing channel token -> 401
    bad_resp = client.post(
        "/api/v1/webhooks/google-calendar",
        headers={"X-Goog-Channel-ID": channel_id, "X-Goog-Channel-Token": "wrong-token", "X-Goog-Resource-State": "exists"},
    )
    assert bad_resp.status_code == 401

    # 2. Valid sync handshake -> 200
    sync_resp = client.post(
        "/api/v1/webhooks/google-calendar",
        headers={"X-Goog-Channel-ID": channel_id, "X-Goog-Channel-Token": raw_token, "X-Goog-Resource-State": "sync"},
    )
    assert sync_resp.status_code == 200
    assert sync_resp.get_json()["state"] == "sync"

    # 3. Incremental pull stores encrypted sync_token_encrypted (never plaintext)
    inc_fixture = json.loads((FIXTURES / "gcal_incremental_events.json").read_text(encoding="utf-8"))
    with app.app_context():
        res_inc = sync_google_channel_incremental(channel_id, fetcher=lambda _cal, _st, _pt: (200, inc_fixture))
        assert res_inc["ok"] is True
        assert res_inc["synced"] == 1
        ch_row = query_one("SELECT sync_token_encrypted FROM calendar_watch_channels WHERE channel_id = %s", (channel_id,))
        assert "gcal-sync-tok-001" not in ch_row["sync_token_encrypted"]
        assert _decrypt_sync_token(ch_row["sync_token_encrypted"]) == "gcal-sync-tok-001"

        # 4. Invalid syncToken (HTTP 410) triggers full-window resync & dedupes Calendly meeting
        resync_fixture = json.loads((FIXTURES / "gcal_sync_410_and_calendly_match.json").read_text(encoding="utf-8"))
        seen_calls = []

        def _fetcher_410(_cal, sync_tok, _pt):
            seen_calls.append(sync_tok)
            if sync_tok == "gcal-sync-tok-001":
                return 410, {"error": "SyncTokenInvalid"}
            return 200, resync_fixture

        res_410 = sync_google_channel_incremental(channel_id, fetcher=_fetcher_410)
        assert seen_calls == ["gcal-sync-tok-001", ""]
        assert res_410["ok"] is True
        assert res_410["full_resync"] is True
        assert res_410["deduped"] >= 1
        # The Calendly copy was NOT duplicated into external_calendar_events
        assert query_one("SELECT 1 FROM external_calendar_events WHERE external_uid = 'gcal-evt-calendly-dup-1001'") is None
        ch_after = query_one("SELECT sync_token_encrypted FROM calendar_watch_channels WHERE channel_id = %s", (channel_id,))
        assert _decrypt_sync_token(ch_after["sync_token_encrypted"]) == "gcal-sync-tok-resync-002"

        # 5. Colleague privacy: personal external event visible to owner, rendered as "Busy" to colleagues
        ed_user = query_one("SELECT u.*, r.code AS role_code, r.is_superadmin FROM users u LEFT JOIN roles r ON r.id = u.role_id WHERE u.email = 'editor@storyzenic.com'")
        s_win = datetime(2026, 10, 20, 0, 0, tzinfo=timezone.utc)
        e_win = datetime(2026, 10, 22, 0, 0, tzinfo=timezone.utc)
        colleague_events = collect_unified_events(ed_user, s_win, e_win, {"external"})
        priv_col = [e for e in colleague_events if e["layer"] == "external" and e["visibility"] == "restricted"]
        assert any(e["title"] == "Busy" and e["location"] == "" for e in priv_col)

        owner_full = query_one("SELECT u.*, r.code AS role_code, r.is_superadmin FROM users u LEFT JOIN roles r ON r.id = u.role_id WHERE u.id = %s", (owner["id"],))
        owner_events = collect_unified_events(owner_full, s_win, e_win, {"external"})
        assert any("Dentist Appointment" in e["title"] for e in owner_events)

        # 6. Push ERP meeting to Google (simulated cleanly, link recorded)
        mtg = query_one("SELECT id FROM meetings WHERE external_uri = 'https://api.calendly.com/scheduled_events/evt-cal-1001'")
        push_res = push_meeting_to_google_calendar(mtg["id"], actor_id=owner["id"])
        assert push_res["ok"] is True
        assert push_res["simulated"] is True


def test_watch_channel_48h_renewal_and_90d_receipt_purge(app):
    import worker

    with app.app_context():
        owner = query_one("SELECT id FROM users WHERE email = 'owner@storyzenic.com'")
        with db_cursor(commit=True) as cur:
            cur.execute(
                """
                INSERT INTO calendar_watch_channels (user_id, provider, calendar_id, channel_id, resource_id, token_hash, expires_at, is_active)
                VALUES
                    (%s, 'google_calendar', 'primary', 'ch-expiring-soon', 'res-old', %s, NOW() + INTERVAL '24 hours', TRUE),
                    (%s, 'google_calendar', 'primary', 'ch-still-fresh', 'res-fresh', %s, NOW() + INTERVAL '96 hours', TRUE)
                ON CONFLICT (channel_id) DO NOTHING
                """,
                (owner["id"], "1" * 64, owner["id"], "2" * 64),
            )
            cur.execute(
                """
                INSERT INTO webhook_receipts (provider, receipt_key, payload_sha256, received_at)
                VALUES
                    ('calendly', 'old-95d', %s, NOW() - INTERVAL '95 days'),
                    ('calendly', 'recent-5d', %s, NOW() - INTERVAL '5 days')
                ON CONFLICT (provider, receipt_key) DO NOTHING
                """,
                ("a" * 64, "b" * 64),
            )

        ren = renew_expiring_watch_channels(hours_ahead=48)
        assert ren["ok"] is True
        assert ren["renewed"] >= 1
        old_row = query_one("SELECT is_active FROM calendar_watch_channels WHERE channel_id = 'ch-expiring-soon'")
        fresh_row = query_one("SELECT is_active FROM calendar_watch_channels WHERE channel_id = 'ch-still-fresh'")
        assert old_row["is_active"] is False
        assert fresh_row["is_active"] is True

        purged = worker.purge_expired_operational_rows()
        assert purged["webhook_receipts"] >= 1
        assert query_one("SELECT 1 FROM webhook_receipts WHERE receipt_key = 'old-95d'") is None
        assert query_one("SELECT 1 FROM webhook_receipts WHERE receipt_key = 'recent-5d'") is not None


def test_workload_capacity_subtracts_scheduled_meeting_hours(app, client):
    with app.app_context():
        emp = query_one(
            """
            SELECT e.id AS emp_id, e.user_id
            FROM employees e
            JOIN users u ON u.id = e.user_id
            JOIN designations d ON d.id = u.designation_id
            LEFT JOIN roles r ON r.id = u.role_id
            WHERE e.user_id IS NOT NULL AND e.status = 'active'
              AND (d.code IN ('editor', 'pm') OR r.code IN ('editor', 'project_manager'))
            ORDER BY e.id LIMIT 1
            """
        )
        assert emp is not None
        today_dh = utc_now().astimezone(DHAKA_TZ).date()
        # Pick a non-Friday day inside the 7-day window
        target_day = today_dh if today_dh.weekday() != 4 else (today_dh + timedelta(days=1))
        m_start = datetime.combine(target_day, datetime.min.time(), tzinfo=DHAKA_TZ).replace(hour=11).astimezone(timezone.utc)
        m_end = m_start + timedelta(hours=2)

    login_as(client, "owner@storyzenic.com", "StoryZenic!2026")
    r_before = client.get(f"/capacity/api/v3/workload?start={target_day.isoformat()}")
    assert r_before.status_code == 200
    before_row = next(r for r in r_before.get_json()["rows"] if r["employee_id"] == emp["emp_id"])
    before_cell = next(c for c in before_row["cells"] if c["key"] == target_day.isoformat())

    with app.app_context(), db_cursor(commit=True) as cur:
        cur.execute(
            """
            INSERT INTO meetings (provider, external_uri, title, event_type_name, starts_at, ends_at, status, host_user_id)
            VALUES ('manual', %s, 'Workload Deduction Call', 'Studio Call', %s, %s, 'scheduled', %s)
            """,
            (f"manual://cap-check-{target_day.isoformat()}", m_start, m_end, emp["user_id"]),
        )

    r_after = client.get(f"/capacity/api/v3/workload?start={target_day.isoformat()}")
    assert r_after.status_code == 200
    after_row = next(r for r in r_after.get_json()["rows"] if r["employee_id"] == emp["emp_id"])
    after_cell = next(c for c in after_row["cells"] if c["key"] == target_day.isoformat())
    assert after_cell["capacity_minutes"] <= before_cell["capacity_minutes"] - 120
    assert after_row["free_2w_hours"] <= before_row["free_2w_hours"] - 1.99
