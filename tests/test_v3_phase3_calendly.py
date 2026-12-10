"""ERP v3 Phase 3: Calendly webhooks (HMAC, replay window, idempotency, reschedule/cancel/no-show, prep/outcome tasks, zero HTTP)."""
from __future__ import annotations

import hashlib
import hmac
import json
import time as time_module
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from app.db import query_all, query_one
from tests.conftest import login_as

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "scheduling"
SIGNING_KEY = "test-calendly-signing-secret-phase3"


def _load_fixture_bytes(filename: str) -> bytes:
    return (FIXTURES / filename).read_bytes()


def _sign(raw_body: bytes, key: str = SIGNING_KEY, ts: int | None = None) -> str:
    t = int(time_module.time()) if ts is None else ts
    sig = hmac.new(key.encode("utf-8"), f"{t}.".encode("utf-8") + raw_body, hashlib.sha256).hexdigest()
    return f"t={t},v1={sig}"


@pytest.fixture(autouse=True)
def _block_outbound_http(monkeypatch):
    import urllib.request

    def _no_http(*_args, **_kwargs):
        raise AssertionError("Phase 3 tests must never make real HTTP requests")

    monkeypatch.setattr(urllib.request, "urlopen", _no_http)


def test_calendly_webhook_disabled_by_default_returns_404(app, client, monkeypatch):
    monkeypatch.setenv("CALENDLY_WEBHOOKS", "off")
    monkeypatch.setenv("CALENDLY_WEBHOOK_SIGNING_KEY", SIGNING_KEY)
    raw = _load_fixture_bytes("calendly_invitee_created.json")
    resp = client.post(
        "/api/v1/webhooks/calendly",
        data=raw,
        content_type="application/json",
        headers={"Calendly-Webhook-Signature": _sign(raw)},
    )
    assert resp.status_code == 404


def test_calendly_signature_validation_401_variants(app, client, monkeypatch):
    monkeypatch.setenv("CALENDLY_WEBHOOKS", "on")
    monkeypatch.setenv("CALENDLY_WEBHOOK_SIGNING_KEY", SIGNING_KEY)
    raw = _load_fixture_bytes("calendly_invitee_created.json")

    # Missing header
    r1 = client.post("/api/v1/webhooks/calendly", data=raw, content_type="application/json")
    assert r1.status_code == 401

    # Wrong signing key
    r2 = client.post(
        "/api/v1/webhooks/calendly",
        data=raw,
        content_type="application/json",
        headers={"Calendly-Webhook-Signature": _sign(raw, key="wrong-key")},
    )
    assert r2.status_code == 401

    # Altered body with original signature
    sig = _sign(raw)
    tampered = raw.replace(b"Maya Rahman", b"Tampered Invitee")
    r3 = client.post(
        "/api/v1/webhooks/calendly",
        data=tampered,
        content_type="application/json",
        headers={"Calendly-Webhook-Signature": sig},
    )
    assert r3.status_code == 401

    # Timestamp older than 3 minutes (replay attack)
    stale_ts = int(time_module.time()) - 240
    r4 = client.post(
        "/api/v1/webhooks/calendly",
        data=raw,
        content_type="application/json",
        headers={"Calendly-Webhook-Signature": _sign(raw, ts=stale_ts)},
    )
    assert r4.status_code == 401


def test_calendly_invitee_created_idempotent_tasks_dhaka_and_ai_brief(app, client, monkeypatch):
    monkeypatch.setenv("CALENDLY_WEBHOOKS", "on")
    monkeypatch.setenv("CALENDLY_WEBHOOK_SIGNING_KEY", SIGNING_KEY)
    raw = _load_fixture_bytes("calendly_invitee_created.json")

    r1 = client.post(
        "/api/v1/webhooks/calendly",
        data=raw,
        content_type="application/json",
        headers={"Calendly-Webhook-Signature": _sign(raw)},
    )
    assert r1.status_code == 200
    d1 = r1.get_json()
    assert d1["ok"] is True
    assert d1["deduplicated"] is False
    mid = d1["meeting_id"]
    lead_id = d1["lead_id"]

    with app.app_context():
        mtg = query_one("SELECT * FROM meetings WHERE id = %s", (mid,))
        assert mtg is not None
        assert mtg["provider"] == "calendly"
        assert mtg["status"] == "scheduled"
        assert mtg["join_url"] == "https://meet.google.com/abc-defg-hij"
        assert mtg["starts_at"].astimezone(ZoneInfo("UTC")).hour == 9
        assert mtg["starts_at"].astimezone(ZoneInfo("Asia/Dhaka")).hour == 15

        lead = query_one("SELECT * FROM leads WHERE id = %s", (lead_id,))
        assert lead["stage"] == "discovery"
        assert lead["utm_source"] == "youtube"
        assert lead["utm_campaign"] == "q4_creator_retainer"

        tasks = query_all("SELECT * FROM internal_tasks WHERE meeting_id = %s ORDER BY id", (mid,))
        by_kind = {t["task_kind"]: t for t in tasks}
        assert "meeting_prep" in by_kind
        assert "meeting_outcome" in by_kind
        prep = by_kind["meeting_prep"]
        outcome = by_kind["meeting_outcome"]
        assert prep["title"].startswith("Prep: call with Maya Rahman")
        assert int((mtg["starts_at"] - prep["due_at"]).total_seconds()) == 7200
        assert int((mtg["starts_at"] - prep["reminder_at"]).total_seconds()) == 900
        assert int((outcome["due_at"] - mtg["ends_at"]).total_seconds()) == 1800
        # Approve-first / prompt injection safety fencing from _untrusted()
        assert "untrusted_text" in str(d1["prep_brief"]["untrusted_answers"])
        assert "Ignore previous instructions" in prep["description_md"]
        assert d1["prep_brief"]["approval_required"] is True
        assert d1["ai_job_status"] in ("queued", "awaiting_review", "fallback_done")

    # Duplicate delivery must not create duplicate meetings or tasks
    r2 = client.post(
        "/api/v1/webhooks/calendly",
        data=raw,
        content_type="application/json",
        headers={"Calendly-Webhook-Signature": _sign(raw)},
    )
    assert r2.status_code == 200
    d2 = r2.get_json()
    assert d2["deduplicated"] is True
    with app.app_context():
        cnt = query_one("SELECT COUNT(*) AS c FROM meetings WHERE external_uri = 'https://api.calendly.com/scheduled_events/evt-cal-1001'")["c"]
        assert cnt == 1


def test_calendly_reschedule_cancel_no_show_routing_and_outcome_log(app, client, monkeypatch):
    monkeypatch.setenv("CALENDLY_WEBHOOKS", "on")
    monkeypatch.setenv("CALENDLY_WEBHOOK_SIGNING_KEY", SIGNING_KEY)

    # 1. Reschedule pair links new meeting -> old meeting and moves tasks
    pair = json.loads(_load_fixture_bytes("calendly_reschedule_pair.json"))
    cancel_raw = json.dumps(pair["cancel_event"]).encode("utf-8")
    new_raw = json.dumps(pair["new_created_event"]).encode("utf-8")

    rc = client.post(
        "/api/v1/webhooks/calendly",
        data=cancel_raw,
        content_type="application/json",
        headers={"Calendly-Webhook-Signature": _sign(cancel_raw)},
    )
    assert rc.status_code == 200
    rn = client.post(
        "/api/v1/webhooks/calendly",
        data=new_raw,
        content_type="application/json",
        headers={"Calendly-Webhook-Signature": _sign(new_raw)},
    )
    assert rn.status_code == 200
    dn = rn.get_json()
    new_mid = dn["meeting_id"]
    old_mid = dn["rescheduled_from_id"]
    assert old_mid is not None and old_mid != new_mid
    with app.app_context():
        old_row = query_one("SELECT status FROM meetings WHERE id = %s", (old_mid,))
        new_row = query_one("SELECT * FROM meetings WHERE id = %s", (new_mid,))
        assert old_row["status"] == "canceled"
        assert new_row["rescheduled_from_id"] == old_mid
        moved = query_all("SELECT * FROM internal_tasks WHERE meeting_id = %s", (new_mid,))
        assert len(moved) >= 2

    # 2. No-show marks meeting no_show, increments lead counter, creates follow-up + AI job
    ns_raw = _load_fixture_bytes("calendly_no_show.json")
    r_ns = client.post(
        "/api/v1/webhooks/calendly",
        data=ns_raw,
        content_type="application/json",
        headers={"Calendly-Webhook-Signature": _sign(ns_raw)},
    )
    assert r_ns.status_code == 200
    with app.app_context():
        m_ns = query_one("SELECT status, no_show_count, lead_id FROM meetings WHERE id = %s", (new_mid,))
        assert m_ns["status"] == "no_show"
        assert m_ns["no_show_count"] >= 1
        lead_ns = query_one("SELECT no_show_count FROM leads WHERE id = %s", (m_ns["lead_id"],))
        assert lead_ns["no_show_count"] >= 1
        ai_job = query_one("SELECT job_type, status FROM ai_jobs WHERE entity_kind = 'lead' AND entity_id = %s ORDER BY id DESC LIMIT 1", (m_ns["lead_id"],))
        assert ai_job is not None and ai_job["status"] in ("queued", "awaiting_review", "fallback_done")

    # 3. Routing form creates person & deal without a meeting
    rf_raw = _load_fixture_bytes("calendly_routing_form.json")
    r_rf = client.post(
        "/api/v1/webhooks/calendly",
        data=rf_raw,
        content_type="application/json",
        headers={"Calendly-Webhook-Signature": _sign(rf_raw)},
    )
    assert r_rf.status_code == 200
    d_rf = r_rf.get_json()
    assert d_rf["lead_id"] is not None
    assert d_rf["person_id"] is not None
    with app.app_context():
        assert query_one("SELECT COUNT(*) AS c FROM meetings WHERE lead_id = %s", (d_rf["lead_id"],))["c"] == 0

    # 4. Log meeting outcome via CRM endpoint completes outcome task & updates deal value
    csrf = login_as(client, "owner@storyzenic.com", "StoryZenic!2026")
    r_out = client.post(
        f"/crm/api/meetings/{new_mid}/outcome",
        json={"outcome": "completed", "value": "4500", "next_step": "Send retainer agreement", "next_date": "2026-10-25", "notes": "Great fit"},
        headers={"X-CSRF-Token": csrf},
    )
    assert r_out.status_code == 200
    with app.app_context():
        done_tasks = query_all("SELECT status FROM internal_tasks WHERE meeting_id = %s AND task_kind = 'meeting_outcome'", (new_mid,))
        assert all(t["status"] == "done" for t in done_tasks)
        m_done = query_one("SELECT status, outcome_status FROM meetings WHERE id = %s", (new_mid,))
        assert m_done["status"] == "completed"
        assert m_done["outcome_status"] == "completed"
