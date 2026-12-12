"""Audit remediation round 4, commit 3 (M5, N2): Telegram uses Dhaka days; late chat leave notices are kept."""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

import psycopg
import pytest

import app.attendance_engine as engine

SECRET = "audit4-telegram-secret"


@pytest.fixture
def chat(test_db_url, monkeypatch):
    """Both chat channels enabled, with one linked employee of their own."""
    monkeypatch.setenv("TELEGRAM_WEBHOOK_SECRET", SECRET)
    with psycopg.connect(test_db_url, autocommit=True) as conn:
        eid = conn.execute(
            "INSERT INTO employees (employee_code, full_name, work_email, department, employment_type, status) "
            "VALUES ('A4-CHAT-' || nextval('employees_id_seq'), 'Audit4 Chat', 'a4-chat-' || currval('employees_id_seq') || '@example.test', 'Production', 'in_house', 'active') RETURNING id"
        ).fetchone()[0]
        saved = conn.execute("SELECT id, is_enabled, role FROM attendance_channels WHERE channel_key IN ('slack', 'telegram')").fetchall()
        for cid, _, _ in saved:
            conn.execute("UPDATE attendance_channels SET is_enabled = TRUE, role = 'fallback' WHERE id = %s", (cid,))
            conn.execute(
                "INSERT INTO attendance_channel_identities (channel_id, employee_id, external_subject, is_active, valid_from) VALUES (%s, %s, %s, TRUE, DATE '2026-01-01')",
                (cid, eid, str(700000 + eid)),
            )
    yield eid
    with psycopg.connect(test_db_url, autocommit=True) as conn:
        conn.execute("UPDATE attendance_channel_identities SET is_active = FALSE WHERE employee_id = %s", (eid,))
        for cid, enabled, role in saved:
            conn.execute("UPDATE attendance_channels SET is_enabled = %s, role = %s WHERE id = %s", (enabled, role, cid))


def _telegram(client, eid, text, at, update_id):
    return client.post(
        "/api/v1/webhooks/telegram",
        headers={"X-Telegram-Bot-Api-Secret-Token": SECRET},
        json={"update_id": update_id, "message": {"message_id": 1, "date": int(at.timestamp()), "text": text, "from": {"id": 700000 + eid}}},
    )


def _one(url, sql, *args):
    with psycopg.connect(url) as conn:
        row = conn.execute(sql, args).fetchone()
        return row[0] if row else None


REPLY = "SELECT payload_json->>'text' FROM integration_events WHERE event_type = 'telegram.attendance_reply' ORDER BY id DESC LIMIT 1"


def _last_night() -> tuple[datetime, date]:
    """02:30 Dhaka on a past day, which is still the previous day in UTC."""
    at = (datetime.now(timezone.utc) - timedelta(days=2)).replace(hour=20, minute=30, second=0, microsecond=0)
    return at, at.date() + timedelta(days=1)


def test_telegram_check_in_after_midnight_belongs_to_the_dhaka_day(client, chat, test_db_url):
    at, dhaka_day = _last_night()
    assert _telegram(client, chat, "/in", at, f"in-{chat}").status_code == 200
    assert _one(test_db_url, "SELECT work_date FROM attendance_recompute_queue WHERE employee_id = %s", chat) == dhaka_day
    assert "02:30" in _one(test_db_url, REPLY)


def test_late_telegram_leave_notice_is_kept_on_the_dhaka_day(client, chat, test_db_url):
    at, dhaka_day = _last_night()
    assert _telegram(client, chat, "/leave", at, f"leave-{chat}").status_code == 200
    with psycopg.connect(test_db_url) as conn:
        row = conn.execute("SELECT leave_date, notified_at, status FROM leave_requests WHERE employee_id = %s", (chat,)).fetchone()
    assert row == (dhaka_day, at, "pending")
    assert dhaka_day.isoformat() in _one(test_db_url, REPLY)


def test_late_slack_leave_notice_is_kept(app, chat, test_db_url, monkeypatch):
    at, dhaka_day = _last_night()

    class Adapter:
        def verify(self, req, channel):
            return True, ""

        def parse(self, req, channel):
            return [{
                "external_event_id": f"slack-leave-{chat}", "external_subject": str(700000 + chat), "external_tenant": "", "event_kind": "leave_notice",
                "occurred_at_utc": at, "clock_source": "provider", "raw_text": "/leave", "payload_sha256": "a" * 64,
            }]

    monkeypatch.setattr(engine, "get_adapter", lambda key: Adapter())
    with app.test_request_context("/api/v1/webhooks/slack/events", method="POST", json={}) as ctx:
        _, code = engine.ingest_slack_attendance_events(ctx.request)
    assert code == 200
    assert _one(test_db_url, "SELECT leave_date FROM leave_requests WHERE employee_id = %s", chat) == dhaka_day


def test_wfh_reply_and_expired_identity(client, chat, test_db_url):
    now = datetime.now(timezone.utc)
    assert _telegram(client, chat, "/wfh", now, f"wfh-{chat}").status_code == 200
    assert "Work-from-home" in _one(test_db_url, REPLY)
    with psycopg.connect(test_db_url, autocommit=True) as conn:
        conn.execute("UPDATE attendance_channel_identities SET valid_to = DATE '2026-01-31' WHERE employee_id = %s", (chat,))
    assert _telegram(client, chat, "/in", now, f"expired-{chat}").status_code == 200
    assert "link your Telegram account" in _one(test_db_url, REPLY)


def test_backdated_leave_without_a_chat_event_is_still_refused(chat, test_db_url):
    with psycopg.connect(test_db_url, options="-c timezone=UTC") as conn, pytest.raises(psycopg.errors.CheckViolation):
        conn.execute(
            "INSERT INTO leave_requests (employee_id, leave_date, leave_type, reason, status, notified_at, notified_via) "
            "VALUES (%s, CURRENT_DATE, 'casual', 'x', 'pending', NOW() - INTERVAL '1 hour', 'telegram')",
            (chat,),
        )
