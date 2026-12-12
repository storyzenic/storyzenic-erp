"""Audit remediation round 4, commit 4 (M4, L3): a failed webhook is processed on retry; ClickUp links stay in their list."""
from __future__ import annotations

import hashlib
import hmac
import json
import time
import uuid

import pytest

from tests.conftest import login_as

OWNER = ("owner@storyzenic.com", "StoryZenic!2026")


@pytest.fixture
def flaky(monkeypatch):
    """trigger_automations fails on the first call only."""
    calls = []

    def trigger(*args, **kwargs):
        calls.append(kwargs.get("idempotency_key_base"))
        if len(calls) == 1:
            raise RuntimeError("database blip")
        return []

    monkeypatch.setattr("app.automation_engine.trigger_automations", trigger)
    monkeypatch.setattr("app.clickup_sync.trigger_automations", trigger)
    return calls


def _status(app, key_like):
    from app.db import query_one

    with app.app_context():
        return query_one("SELECT status FROM webhook_idempotency_events WHERE idempotency_key LIKE %s", (key_like,))["status"]


def _inbound(app, client):
    from app.adapters import encrypt_credentials
    from app.db import db_cursor

    slug, secret = f"audit4-{uuid.uuid4().hex[:16]}", "audit4-inbound-secret"
    with app.app_context(), db_cursor(commit=True) as cur:
        cur.execute("INSERT INTO inbound_webhook_endpoints (slug, label, secret_encrypted, is_enabled) VALUES (%s, 'audit4', %s, TRUE)", (slug, encrypt_credentials({"current": secret})))

    def send():
        ts, raw = str(int(time.time())), b'{"x": 1}'
        sig = hmac.new(secret.encode(), ts.encode() + b"." + raw, hashlib.sha256).hexdigest()
        return client.post(f"/api/v1/webhooks/in/{slug}", data=raw, headers={"Content-Type": "application/json", "X-SZ-Timestamp": ts, "X-SZ-Signature": f"v1={sig}", "X-SZ-Event-Id": "evt-1"})

    return slug, send


def test_inbound_event_is_processed_once_after_a_failed_first_attempt(app, client, flaky):
    slug, send = _inbound(app, client)
    with pytest.raises(RuntimeError):
        send()
    assert _status(app, f"in:{slug}:%") == "failed"
    assert send().status_code == 202
    assert _status(app, f"in:{slug}:%") == "processed"
    res = send()
    assert res.status_code == 200 and res.get_json()["duplicate"] is True
    assert len(flaky) == 2


def test_event_in_progress_is_retried_later_and_an_abandoned_claim_expires(app, client, monkeypatch):
    from app.db import db_cursor

    monkeypatch.setattr("app.automation_engine.trigger_automations", lambda *a, **k: [])
    slug, send = _inbound(app, client)
    with app.app_context(), db_cursor(commit=True) as cur:
        cur.execute("INSERT INTO webhook_idempotency_events (provider, idempotency_key, event_type, status, created_at) VALUES ('inbound_webhook', %s, 'webhook.received', 'processing', NOW())", (f"in:{slug}:evt-1",))
    assert send().status_code == 503
    with app.app_context(), db_cursor(commit=True) as cur:
        cur.execute("UPDATE webhook_idempotency_events SET created_at = NOW() - INTERVAL '10 minutes' WHERE idempotency_key = %s", (f"in:{slug}:evt-1",))
    assert send().status_code == 202


@pytest.fixture
def clickup(app, client):
    """One linked deliverable plus two list bindings: the owner of the link and a stranger."""
    from app.db import db_cursor, query_one
    from app.utils import utc_now

    tag = uuid.uuid4().hex[:8]
    csrf = login_as(client, *OWNER)
    bindings = {}
    for name in ("own", "other"):
        res = client.post("/integrations/api/clickup/bindings", headers={"X-CSRF-Token": csrf}, json={
            "clickup_list_id": f"a4-{name}-{tag}", "status_map_json": {"in qc": "internal_qc"}, "conflict_policy": "clickup_wins", "direction": "two_way"})
        assert res.status_code == 201
        bindings[name] = (res.get_json()["binding"]["id"], res.get_json()["webhook_secret"])
    with app.app_context(), db_cursor(commit=True) as cur:
        cur.execute("SELECT id, client_id FROM projects ORDER BY id LIMIT 1")
        proj = cur.fetchone()
        cur.execute(
            "INSERT INTO deliverables (project_id, client_id, title, stage, priority, due_at, footage_received_at) VALUES (%s, %s, 'Audit4 before', 'internal_qc', 2, NOW() + INTERVAL '2 days', %s) RETURNING id",
            (proj["id"], proj["client_id"], utc_now()),
        )
        did = cur.fetchone()["id"]
        cur.execute("INSERT INTO external_object_links (provider, external_id, external_container_id, entity_kind, entity_id) VALUES ('clickup', %s, %s, 'deliverable', %s)", (f"a4-task-{tag}", f"a4-own-{tag}", did))

    def send(name, event_id, **body):
        bid, secret = bindings[name]
        raw = json.dumps({"event": "taskUpdated", "webhook_id": f"wh-{tag}", "task_id": f"a4-task-{tag}", "history_items": [{"id": event_id}], **body}).encode()
        return client.post(f"/api/v1/webhooks/clickup/{bid}", data=raw, content_type="application/json", headers={"X-Signature": hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()})

    def title():
        with app.app_context():
            return query_one("SELECT title FROM deliverables WHERE id = %s", (did,))["title"]

    def link_state():
        with app.app_context():
            return query_one("SELECT sync_state FROM external_object_links WHERE external_id = %s", (f"a4-task-{tag}",))["sync_state"]

    return send, title, link_state


def test_clickup_event_is_finished_by_the_retry(clickup, flaky):
    send, title, _ = clickup
    with pytest.raises(RuntimeError):
        send("own", "h1", task={"name": "Audit4 after"})
    res = send("own", "h1", task={"name": "Audit4 after"})
    assert res.status_code == 200 and "duplicate" not in res.get_json()
    assert title() == "Audit4 after" and len(flaky) == 2 and flaky[0] == flaky[1]
    assert send("own", "h1", task={"name": "Audit4 after"}).get_json()["duplicate"] is True


def test_clickup_binding_cannot_touch_links_of_another_list(clickup):
    send, title, link_state = clickup
    assert send("other", "h1", task={"name": "Hijacked"}).get_json()["linked"] is False
    assert send("other", "h2", event="taskDeleted").get_json()["unlinked"] is False
    assert (title(), link_state()) == ("Audit4 before", "linked")


def test_clickup_binding_refuses_a_short_webhook_secret(client):
    csrf = login_as(client, *OWNER)
    res = client.post("/integrations/api/clickup/bindings", headers={"X-CSRF-Token": csrf}, json={"clickup_list_id": "a4-short", "webhook_secret": "short"})
    assert res.status_code == 400 and "16 characters" in res.get_json()["error"]
