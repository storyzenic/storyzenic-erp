"""Phase 4 Exit Test: Inbound webhook signature, timestamp, replay, size, rotation & schema."""
from __future__ import annotations

import hashlib
import hmac
import json
import time

from tests.conftest import login_as


def _sign(secret: str, ts: int, raw: bytes) -> str:
    msg = f"{ts}.".encode("utf-8") + raw
    return "v1=" + hmac.new(secret.encode("utf-8"), msg, hashlib.sha256).hexdigest()


def test_inbound_webhook_security_checks_and_rotation(app, client):
    csrf = login_as(client, "owner@storyzenic.com", "StoryZenic!2026")
    r_create = client.post(
        "/integrations/api/inbound-webhooks",
        json={
            "label": "Test Framer Intake Hook",
            "slug": "framer-intake-test-001",
            "replay_window_seconds": 60,
            "max_body_bytes": 1024,
            "payload_schema_json": {
                "type": "object",
                "required": ["event", "title"],
                "properties": {
                    "event": {"type": "string", "enum": ["lead.created", "clip.ready"]},
                    "title": {"type": "string", "maxLength": 40},
                },
            },
        },
        headers={"X-CSRF-Token": csrf},
    )
    assert r_create.status_code == 201, r_create.get_json()
    ep_id = int(r_create.get_json()["endpoint"]["id"])
    secret1 = r_create.get_json()["secret"]

    # Create a matching webhook.received v2 automation rule
    r_rule = client.post(
        "/api/automations/rules",
        json={
            "engine_version": 2,
            "name": "Webhook Inbound Receiver",
            "trigger_event": "webhook.received",
            "condition_json": {"field": "body.event", "op": "eq", "value": "clip.ready"},
            "actions_json": [{"type": "notify_user", "config": {"user_id": 1, "title": "Hook {{body.title}}"}}],
        },
        headers={"X-CSRF-Token": csrf},
    )
    assert r_rule.status_code == 201, r_rule.get_json()

    url = "/api/v1/webhooks/in/framer-intake-test-001"
    now_ts = int(time.time())
    good_raw = json.dumps({"event": "clip.ready", "title": "Intro Cut"}).encode("utf-8")

    # 1. Size > max_body_bytes -> 413
    oversize_raw = json.dumps({"event": "clip.ready", "title": "x" * 1100}).encode("utf-8")
    r_413 = client.post(
        url,
        data=oversize_raw,
        content_type="application/json",
        headers={"X-SZ-Timestamp": str(now_ts), "X-SZ-Signature": _sign(secret1, now_ts, oversize_raw), "X-SZ-Event-Id": "ev-big"},
    )
    assert r_413.status_code == 413

    # 2. Stale timestamp -> 401
    old_ts = now_ts - 300
    r_ts = client.post(
        url,
        data=good_raw,
        content_type="application/json",
        headers={"X-SZ-Timestamp": str(old_ts), "X-SZ-Signature": _sign(secret1, old_ts, good_raw), "X-SZ-Event-Id": "ev-old"},
    )
    assert r_ts.status_code == 401

    # 3. Bad signature -> 401
    r_sig = client.post(
        url,
        data=good_raw,
        content_type="application/json",
        headers={"X-SZ-Timestamp": str(now_ts), "X-SZ-Signature": "v1=deadbeef", "X-SZ-Event-Id": "ev-badsig"},
    )
    assert r_sig.status_code == 401

    # 4. Schema violation -> 422
    bad_schema = json.dumps({"event": "unknown.evt", "title": "x"}).encode("utf-8")
    r_422 = client.post(
        url,
        data=bad_schema,
        content_type="application/json",
        headers={"X-SZ-Timestamp": str(now_ts), "X-SZ-Signature": _sign(secret1, now_ts, bad_schema), "X-SZ-Event-Id": "ev-schema"},
    )
    assert r_422.status_code == 422

    # 5. Valid request -> 202 and fires webhook.received rule
    r_202 = client.post(
        url,
        data=good_raw,
        content_type="application/json",
        headers={"X-SZ-Timestamp": str(now_ts), "X-SZ-Signature": _sign(secret1, now_ts, good_raw), "X-SZ-Event-Id": "ev-ok-1"},
    )
    assert r_202.status_code == 202, r_202.get_json()
    assert len(r_202.get_json()["automation_runs"]) >= 1

    # 6. Replay same X-SZ-Event-Id -> 200 {"duplicate": true}
    r_dup = client.post(
        url,
        data=good_raw,
        content_type="application/json",
        headers={"X-SZ-Timestamp": str(now_ts), "X-SZ-Signature": _sign(secret1, now_ts, good_raw), "X-SZ-Event-Id": "ev-ok-1"},
    )
    assert r_dup.status_code == 200
    assert r_dup.get_json().get("duplicate") is True

    # 7. Rotate secret: both previous (for 24h) and new secret work!
    r_rot = client.post(f"/integrations/api/inbound-webhooks/{ep_id}/rotate", headers={"X-CSRF-Token": csrf})
    assert r_rot.status_code == 200
    secret2 = r_rot.get_json()["secret"]

    r_prev = client.post(
        url,
        data=good_raw,
        content_type="application/json",
        headers={"X-SZ-Timestamp": str(now_ts), "X-SZ-Signature": _sign(secret1, now_ts, good_raw), "X-SZ-Event-Id": "ev-prev-2"},
    )
    assert r_prev.status_code == 202

    r_new = client.post(
        url,
        data=good_raw,
        content_type="application/json",
        headers={"X-SZ-Timestamp": str(now_ts), "X-SZ-Signature": _sign(secret2, now_ts, good_raw), "X-SZ-Event-Id": "ev-new-3"},
    )
    assert r_new.status_code == 202
