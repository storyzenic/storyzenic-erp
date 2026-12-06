"""Round-3 audit D remediation tests (R3-D-01..R3-D-12)."""
from __future__ import annotations

import hashlib
import hmac
import json
import socket
import time
import uuid

import pytest

from app.db import db_cursor, query_one
from tests.conftest import login_as

OWNER = ("owner@storyzenic.com", "StoryZenic!2026")
BD = ("bd@storyzenic.com", "BD!2026")
PM = ("pm@storyzenic.com", "PM!2026")
EDITOR = ("editor@storyzenic.com", "Editor!2026")
CLIENT = ("client@creatorhub.example", "Client!2026")


def _uniq(prefix: str = "r3") -> str:
    return f"{prefix}{uuid.uuid4().hex[:8]}"


def _post(client, csrf, url, payload=None):
    return client.post(url, headers={"X-CSRF-Token": csrf}, json=payload if payload is not None else {})


def _mk_lead(client, csrf, **extra):
    body = {"lead_name": _uniq("Lead"), "brand_name": _uniq("Brand"), "estimated_budget": 1000, "currency": "USD"}
    body.update(extra)
    r = _post(client, csrf, "/crm/api/leads", body)
    assert r.status_code == 201, r.get_json()
    return r.get_json()["lead"]


def _set_connection(app, provider, enabled, sandbox):
    with app.app_context():
        with db_cursor(commit=True) as cur:
            cur.execute("SELECT is_enabled, sandbox_mode FROM integration_connections WHERE provider = %s", (provider,))
            old = cur.fetchone()
            cur.execute(
                "UPDATE integration_connections SET is_enabled = %s, sandbox_mode = %s WHERE provider = %s",
                (enabled, sandbox, provider),
            )
    return old


def test_r3_d01_bd_cannot_retarget_or_self_sign_a_proposal(app, client):
    csrf = login_as(client, *BD)
    lead = _mk_lead(client, csrf, contact_email=f"{_uniq()}@client.example")
    prop = _post(client, csrf, "/crm/api/proposals", {"lead_id": lead["id"], "total_amount": 1800, "currency": "USD", "deposit_percent": 50})
    assert prop.status_code == 201, prop.get_json()
    pid = prop.get_json()["proposal"]["id"]
    staff = _post(client, csrf, "/api/esign/create", {"entity_type": "proposal", "entity_id": pid, "recipient_email": BD[0]})
    assert staff.status_code == 403
    other = _post(client, csrf, "/api/esign/create", {"entity_type": "proposal", "entity_id": pid, "recipient_email": "bd-personal@mail.example"})
    assert other.status_code == 403
    bound = _post(client, csrf, "/api/esign/create", {"entity_type": "proposal", "entity_id": pid})
    assert bound.status_code == 201
    body = bound.get_json()
    assert "sign_url" not in body and "mailbox_code" not in body
    with app.app_context():
        row = query_one("SELECT token, sign_code_hash FROM esign_requests WHERE id = %s", (body["esign"]["id"],))
    from tests.conftest import get_csrf_from_html

    client.get("/logout")
    page = client.get(f"/sign/{row['token']}")
    csrf_pub = get_csrf_from_html(page.get_data(as_text=True))
    refused = client.post(f"/sign/{row['token']}", data={"decision": "signed", "signer_name": "A Real Client", "csrf_token": csrf_pub})
    assert refused.status_code == 400
    with app.app_context():
        assert query_one("SELECT status FROM proposals WHERE id = %s", (pid,))["status"] == "sent"
    assert _post(client, login_as(client, *BD), f"/crm/api/proposals/{pid}/convert").status_code == 409


def test_r3_d01_verified_mailbox_code_accepts_and_activates_on_convert(app, client):
    csrf = login_as(client, *OWNER)
    lead = _mk_lead(client, csrf, contact_email=f"{_uniq()}@buyer.example")
    pid = _post(client, csrf, "/crm/api/proposals", {"lead_id": lead["id"], "total_amount": 2200, "currency": "USD"}).get_json()["proposal"]["id"]
    created = _post(client, csrf, "/api/esign/create", {"entity_type": "proposal", "entity_id": pid}).get_json()
    from tests.conftest import get_csrf_from_html

    client.get("/logout")
    token = created["sign_url"].rsplit("/", 1)[1]
    page_csrf = get_csrf_from_html(client.get(created["sign_url"]).get_data(as_text=True))
    signed = client.post(
        created["sign_url"],
        data={"decision": "signed", "signer_name": "Buyer Legal", "mailbox_code": created["mailbox_code"], "csrf_token": page_csrf},
    )
    assert signed.status_code == 200
    csrf = login_as(client, *BD)
    with app.app_context():
        with db_cursor(commit=True) as cur:
            cur.execute("UPDATE leads SET owner_id = (SELECT id FROM users WHERE email = %s) WHERE id = %s", (BD[0], lead["id"]))
        assert query_one("SELECT sign_code_verified_at FROM esign_requests WHERE token = %s", (token,))["sign_code_verified_at"] is not None
    converted = _post(client, csrf, f"/crm/api/proposals/{pid}/convert")
    assert converted.status_code == 201, converted.get_json()
    with app.app_context():
        assert query_one("SELECT status FROM contracts WHERE id = %s", (converted.get_json()["contract_id"],))["status"] == "active"


def test_r3_d01_unbound_acceptance_does_not_create_an_active_contract(app, client):
    csrf = login_as(client, *BD)
    lead = _mk_lead(client, csrf, contact_email=f"{_uniq()}@buyer.example")
    pid = _post(client, csrf, "/crm/api/proposals", {"lead_id": lead["id"], "total_amount": 900, "currency": "USD"}).get_json()["proposal"]["id"]
    with app.app_context():
        with db_cursor(commit=True) as cur:
            cur.execute("UPDATE proposals SET status = 'accepted' WHERE id = %s", (pid,))
    converted = _post(client, csrf, f"/crm/api/proposals/{pid}/convert")
    assert converted.status_code == 201, converted.get_json()
    with app.app_context():
        assert query_one("SELECT status FROM contracts WHERE id = %s", (converted.get_json()["contract_id"],))["status"] == "paused"
        assert query_one("SELECT status FROM invoices WHERE id = %s", (converted.get_json()["invoice_id"],))["status"] == "draft"


def test_r3_d02_conversion_rejects_terms_outside_the_contract_caps(app, client):
    csrf = login_as(client, *OWNER)
    lead = _mk_lead(client, csrf)
    pid = _post(client, csrf, "/crm/api/proposals", {"lead_id": lead["id"], "total_amount": 1000, "currency": "USD"}).get_json()["proposal"]["id"]
    with app.app_context():
        before = query_one("SELECT COUNT(*) AS c FROM journal_entries")["c"]
        with db_cursor(commit=True) as cur:
            cur.execute("UPDATE proposals SET total_amount = 10000001, included_revisions = 80 WHERE id = %s", (pid,))
    refused = _post(client, csrf, f"/crm/api/proposals/{pid}/convert")
    assert refused.status_code == 422
    with app.app_context():
        assert query_one("SELECT status FROM proposals WHERE id = %s", (pid,))["status"] == "sent"
        assert query_one("SELECT COUNT(*) AS c FROM journal_entries")["c"] == before
    assert _post(client, csrf, "/crm/api/proposals", {"lead_id": lead["id"], "total_amount": 10000001, "currency": "USD"}).status_code == 422


def test_r3_d03_live_website_writes_need_approve_and_keep_omitted_fields(app, client):
    csrf = login_as(client, *OWNER)
    marker = _uniq("Hero")
    assert _post(client, csrf, "/website/api/settings", {"hero_headline": marker, "contact_email": "keep@brand.example"}).status_code == 200
    assert _post(client, csrf, "/website/api/settings", {"announcement_banner": "Only the banner"}).status_code == 200
    with app.app_context():
        row = query_one("SELECT hero_headline, contact_email, announcement_banner FROM website_settings WHERE id = 1")
    assert row["hero_headline"] == marker and row["contact_email"] == "keep@brand.example" and row["announcement_banner"] == "Only the banner"
    csrf_bd = login_as(client, *BD)
    for path, body in (
        ("/website/api/settings", {"hero_headline": "BD takeover"}),
        ("/website/api/projects", {"title": _uniq("Proj")}),
        ("/website/api/creators", {"name": "N", "handle": _uniq("@h")}),
        ("/website/api/services", {"title": _uniq("Svc")}),
        ("/website/api/testimonials", {"author_name": "A", "quote": "Q"}),
    ):
        assert _post(client, csrf_bd, path, body).status_code == 403, path
    csrf = login_as(client, *OWNER)
    slug = _uniq("slug")
    created = _post(client, csrf, "/website/api/projects", {"title": "Hidden cut", "slug": slug})
    assert created.status_code == 201 and created.get_json()["project"]["status"] == "draft"
    client.get("/logout")
    public = client.get("/api/public/v1/website/portfolio").get_json()["projects"]
    assert slug not in {p["slug"] for p in public}


def test_r3_d04_sequences_need_approval_to_go_live_and_skip_unassigned_leads(app, client):
    csrf = login_as(client, *BD)
    seq = _post(client, csrf, "/crm/api/sequences", {"name": _uniq("seq"), "steps": [{"delay_days": 0, "subject": "s", "body_text": "b"}]}).get_json()["sequence"]
    assert seq["is_active"] is False
    assert _post(client, csrf, f"/crm/api/sequences/{seq['id']}/activate", {}).status_code == 403
    addr = f"{_uniq()}@unowned.example"
    with app.app_context():
        with db_cursor(commit=True) as cur:
            cur.execute(
                "INSERT INTO leads (lead_name, contact_email, email_unverified, owner_id) VALUES ('Unassigned', %s, FALSE, NULL) RETURNING id",
                (addr,),
            )
            lid = cur.fetchone()["id"]
    csrf_o = login_as(client, *OWNER)
    assert _post(client, csrf_o, f"/crm/api/sequences/{seq['id']}/activate", {}).status_code == 200
    csrf = login_as(client, *BD)
    assert _post(client, csrf, f"/crm/api/sequences/{seq['id']}/enroll", {"lead_ids": [lid]}).get_json()["enrolled"] == 1
    mine = _mk_lead(client, csrf, contact_email=f"{_uniq()}@owned.example")
    assert _post(client, csrf, f"/crm/api/sequences/{seq['id']}/enroll", {"lead_ids": [mine["id"]]}).get_json()["enrolled"] == 1
    ran = _post(client, csrf, "/crm/api/sequences/process", {})
    assert ran.status_code == 200
    with app.app_context():
        assert query_one("SELECT COUNT(*) AS c FROM email_deliveries WHERE sequence_id = %s AND lead_id = %s", (seq["id"], lid))["c"] == 0
        assert query_one("SELECT COUNT(*) AS c FROM email_deliveries WHERE sequence_id = %s AND lead_id = %s", (seq["id"], mine["id"]))["c"] == 1
    old = _set_connection(app, "resend", True, False)
    try:
        with app.app_context():
            with db_cursor(commit=True) as cur:
                cur.execute(
                    "UPDATE email_sequence_enrollments SET current_step = 0, status = 'active', next_run_at = NOW(), claimed_at = NULL WHERE sequence_id = %s AND lead_id = %s",
                    (seq["id"], mine["id"]),
                )
        blocked = _post(client, csrf, "/crm/api/sequences/process", {})
        assert blocked.status_code == 403
    finally:
        _set_connection(app, "resend", bool(old["is_enabled"]), bool(old["sandbox_mode"]))
    preview = _post(client, csrf, "/crm/api/sequences/process", {"dry_run": True})
    assert preview.status_code == 200 and preview.get_json()["dry_run"] is True


def test_r3_d05_unauthenticated_leads_are_not_marketing_consented(app, client, monkeypatch):
    from app.crm_journey import _select_campaign_recipients

    monkeypatch.setenv("FRAMER_WEBHOOK_SECRET", "r3-framer-secret")
    addr = f"{_uniq()}@framer-victim.example"
    payload = json.dumps({"submission_id": _uniq("frm"), "name": "Victim", "email": addr, "budget": 100}).encode()
    sig = "sha256=" + hmac.new(b"r3-framer-secret", payload, hashlib.sha256).hexdigest()
    created = client.post("/api/v1/webhooks/framer", data=payload, content_type="application/json", headers={"X-Framer-Signature": sig})
    assert created.status_code == 200 and created.get_json()["created"] is True
    lead_id = created.get_json()["lead_id"]
    with app.app_context():
        assert query_one("SELECT email_unverified, consent_confirmed_at FROM leads WHERE id = %s", (lead_id,))["email_unverified"] is True
        assert addr not in {r["contact_email"] for r in _select_campaign_recipients("all_leads")}
    csrf = login_as(client, *BD)
    imported = _post(
        client,
        csrf,
        "/crm/api/leads/import",
        {"leads": [{"lead_name": "Known", "contact_email": f"{_uniq()}@known.example"}]},
    )
    assert imported.status_code == 201
    known_id = imported.get_json()["lead_ids"][0]
    with app.app_context():
        row = query_one("SELECT email_unverified, consent_confirmed_at FROM leads WHERE id = %s", (known_id,))
        assert row["email_unverified"] is False and row["consent_confirmed_at"] is not None
    tok = _post(
        client,
        login_as(client, *OWNER),
        "/integrations/api/mcp-tokens",
        {"label": _uniq("mcp"), "allowed_tools": ["create_lead_draft"], "current_password": OWNER[1]},
    ).get_json()["token"]
    mcp_email = f"{_uniq()}@mcp.example"
    mcp = client.post(
        "/api/v1/mcp",
        headers={"Authorization": f"Bearer {tok}"},
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "create_lead_draft", "arguments": {"lead_name": "Agent", "contact_email": mcp_email}}},
    )
    assert mcp.status_code == 200, mcp.get_json()
    with app.app_context():
        assert query_one("SELECT email_unverified FROM leads WHERE contact_email = %s", (mcp_email,))["email_unverified"] is True


def test_r3_d06_final_delivery_link_stays_off_the_portal_until_client_approval(app, client):
    csrf_pm = login_as(client, *PM)
    with app.app_context():
        editor = query_one("SELECT e.id FROM employees e JOIN users u ON u.id = e.user_id WHERE u.email = %s", (EDITOR[0],))
        portal_client = query_one("SELECT client_id FROM users WHERE email = %s", (CLIENT[0],))["client_id"]
        proj = query_one("SELECT id, client_id FROM projects WHERE client_id = %s ORDER BY id DESC LIMIT 1", (portal_client,))
        if not proj:
            with db_cursor(commit=True) as cur:
                cur.execute(
                    "INSERT INTO projects (client_id, title, currency) VALUES (%s, %s, 'USD') RETURNING id, client_id",
                    (portal_client, _uniq("Proj")),
                )
                proj = cur.fetchone()
    did = _post(
        client,
        csrf_pm,
        "/production/api/deliverables",
        {"project_id": proj["id"], "title": _uniq("Cut"), "assigned_editor_id": editor["id"], "included_revisions": 1, "sla_hours": 48},
    ).get_json()["deliverable"]["id"]
    with app.app_context():
        with db_cursor(commit=True) as cur:
            cur.execute("UPDATE deliverables SET client_approved_at = NULL WHERE id = %s", (did,))
    csrf_ed = login_as(client, *EDITOR)
    url = f"https://drive.google.com/file/d/{_uniq('file')}"
    assert _post(client, csrf_ed, f"/production/api/deliverables/{did}/links", {"url": url, "link_kind": "final_delivery"}).status_code == 403
    csrf_pm = login_as(client, *PM)
    assert _post(client, csrf_pm, f"/production/api/deliverables/{did}/links", {"url": url, "link_kind": "final_delivery"}).status_code == 201
    login_as(client, *CLIENT)
    assert url not in client.get("/portal").get_data(as_text=True)
    with app.app_context():
        with db_cursor(commit=True) as cur:
            cur.execute("UPDATE deliverables SET client_approved_at = NOW() WHERE id = %s", (did,))
    assert url in client.get("/portal").get_data(as_text=True)
    csrf_ed = login_as(client, *EDITOR)
    assert _post(client, csrf_ed, f"/production/api/deliverables/{did}/links", {"url": "https://drive.google.com/file/d/afterok", "link_kind": "final_delivery"}).status_code == 201


def test_r3_d07_sandbox_telegram_link_returns_the_code_and_does_not_store_it(app, client):
    old = _set_connection(app, "telegram", True, True)
    try:
        csrf = login_as(client, *OWNER)
        r = _post(client, csrf, "/integrations/api/telegram-links", {"telegram_user_id": "555000111"})
        body = r.get_json()
        assert r.status_code == 201
        assert body["code_delivery"] == "not_sent_sandbox" and body["verification_code"]
        code = body["verification_code"]
        with app.app_context():
            ev = query_one(
                "SELECT payload_json::text AS payload, idempotency_key FROM integration_events WHERE provider = 'telegram' ORDER BY id DESC LIMIT 1"
            )
        assert code not in ev["payload"] and code not in (ev["idempotency_key"] or "")
        assert _post(client, csrf, f"/integrations/api/telegram-links/{body['link']['id']}/verify", {"code": code}).status_code == 200
    finally:
        _set_connection(app, "telegram", bool(old["is_enabled"]), bool(old["sandbox_mode"]))


def test_r3_d08_frameio_style_memory_is_pending(app, client, monkeypatch):
    monkeypatch.setenv("FRAMEIO_WEBHOOK_SECRET", "r3-frameio")
    csrf = login_as(client, *PM)
    with app.app_context():
        proj = query_one("SELECT id, client_id FROM projects ORDER BY id DESC LIMIT 1")
    did = _post(
        client,
        csrf,
        "/production/api/deliverables",
        {"project_id": proj["id"], "title": _uniq("Review"), "included_revisions": 1, "sla_hours": 24},
    ).get_json()["deliverable"]["id"]
    payload = {"event_id": _uniq("fio"), "deliverable_id": did, "comment": "Keep the lower third", "remember_style": True, "style_title": _uniq("Rule")}
    raw = json.dumps(payload).encode()
    ts = str(int(time.time()))
    sig = hmac.new(b"r3-frameio", ts.encode() + b"." + raw, hashlib.sha256).hexdigest()
    res = client.post("/api/v1/webhooks/review", data=raw, content_type="application/json", headers={"X-Review-Timestamp": ts, "X-Review-Signature": sig})
    assert res.status_code == 201, res.get_json()
    with app.app_context():
        rule = query_one(
            "SELECT review_status FROM client_style_memory WHERE client_id = %s AND rule_title = %s",
            (proj["client_id"], payload["style_title"]),
        )
        assert rule["review_status"] == "pending"
        visible = query_one(
            "SELECT COUNT(*) AS c FROM client_style_memory WHERE client_id = %s AND rule_title = %s AND review_status = 'approved'",
            (proj["client_id"], payload["style_title"]),
        )
    assert visible["c"] == 0


def test_r3_d09_dry_run_does_not_consume_a_campaign(app, client):
    csrf = login_as(client, *BD)
    _mk_lead(client, csrf, contact_email=f"{_uniq()}@dry.example")
    camp = _post(client, csrf, "/crm/api/campaigns", {"name": _uniq(), "subject": "s", "body_text": "b"}).get_json()["campaign"]
    preview = _post(client, csrf, f"/crm/api/campaigns/{camp['id']}/send", {"dry_run": True})
    assert preview.status_code == 200 and preview.get_json()["dry_run"] is True and preview.get_json()["sent"] >= 1
    again = _post(client, csrf, f"/crm/api/campaigns/{camp['id']}/send", {"dry_run": True})
    assert again.status_code == 200
    with app.app_context():
        assert query_one("SELECT status FROM email_campaigns WHERE id = %s", (camp["id"],))["status"] == "draft"
        assert query_one("SELECT COUNT(*) AS c FROM email_deliveries WHERE campaign_id = %s", (camp["id"],))["c"] == 0
    csrf_o = login_as(client, *OWNER)
    foreign = _post(client, csrf_o, "/crm/api/campaigns", {"name": _uniq(), "subject": "s", "body_text": "b"}).get_json()["campaign"]
    assert _post(client, login_as(client, *BD), f"/crm/api/campaigns/{foreign['id']}/send", {"dry_run": True}).status_code == 403
    csrf_o = login_as(client, *OWNER)
    assert _post(client, csrf_o, f"/crm/api/campaigns/{camp['id']}/send", {}).status_code == 200


def test_r3_d10_failed_slack_action_does_not_burn_the_signature(app, client, monkeypatch):
    import app.blueprints.production as production

    secret = "r3-slack-secret"
    monkeypatch.setenv("SLACK_SIGNING_SECRET", secret)
    with app.app_context():
        uid = query_one("SELECT id FROM users WHERE email = %s", (OWNER[0],))["id"]
        with db_cursor(commit=True) as cur:
            cur.execute("DELETE FROM slack_user_links WHERE user_id = %s OR slack_user_id = 'U_R3_D10'", (uid,))
            cur.execute("INSERT INTO slack_user_links (user_id, slack_user_id) VALUES (%s, 'U_R3_D10')", (uid,))
        proj = query_one("SELECT id FROM projects ORDER BY id DESC LIMIT 1")
    csrf = login_as(client, *PM)
    did = _post(
        client,
        csrf,
        "/production/api/deliverables",
        {"project_id": proj["id"], "title": _uniq("Slack"), "included_revisions": 1, "sla_hours": 24},
    ).get_json()["deliverable"]["id"]
    calls = {"n": 0}
    real = production.execute_stage_transition

    def flaky(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            return {"error": "temporary"}, 500
        return real(*args, **kwargs)

    monkeypatch.setattr(production, "execute_stage_transition", flaky)
    payload = {"action": "advance_stage", "slack_user_id": "U_R3_D10", "deliverable_id": did, "to_stage": "rough_cut"}
    raw = json.dumps(payload).encode()
    ts = str(int(time.time()))
    sig = "v0=" + hmac.new(secret.encode(), b"v0:" + ts.encode() + b":" + raw, hashlib.sha256).hexdigest()
    headers = {"X-Slack-Request-Timestamp": ts, "X-Slack-Signature": sig}
    first = client.post("/api/v1/webhooks/slack/actions", data=raw, content_type="application/json", headers=headers)
    assert first.status_code == 500
    with app.app_context():
        assert query_one("SELECT COUNT(*) AS c FROM webhook_idempotency_events WHERE idempotency_key = %s", (sig,))["c"] == 0
    second = client.post("/api/v1/webhooks/slack/actions", data=raw, content_type="application/json", headers=headers)
    assert second.status_code == 200, second.get_json()
    with app.app_context():
        stored = query_one("SELECT payload_json FROM webhook_idempotency_events WHERE idempotency_key = %s", (sig,))["payload_json"]
        assert stored["body_sha256"] == hashlib.sha256(raw).hexdigest()
        assert stored != {}
    third = client.post("/api/v1/webhooks/slack/actions", data=raw, content_type="application/json", headers=headers)
    assert third.status_code == 200 and third.get_json().get("deduplicated") is True


def test_r3_d11_declined_proposal_cannot_be_converted_after_the_lock(app, client):
    csrf = login_as(client, *OWNER)
    lead = _mk_lead(client, csrf)
    pid = _post(client, csrf, "/crm/api/proposals", {"lead_id": lead["id"], "total_amount": 800, "currency": "USD"}).get_json()["proposal"]["id"]
    with app.app_context():
        with db_cursor(commit=True) as cur:
            cur.execute("UPDATE proposals SET status = 'declined' WHERE id = %s", (pid,))
        before = query_one("SELECT COUNT(*) AS c FROM contracts")["c"]
    assert _post(client, csrf, f"/crm/api/proposals/{pid}/convert").status_code == 409
    with app.app_context():
        assert query_one("SELECT COUNT(*) AS c FROM contracts")["c"] == before
        assert query_one("SELECT status FROM proposals WHERE id = %s", (pid,))["status"] == "declined"


def test_r3_d12_smtp_resolution_uses_a_deadline(monkeypatch):
    import app.adapters as adapters

    real_lookup = adapters._getaddrinfo_with_timeout

    def slow_getaddrinfo(*_a, **_k):
        time.sleep(0.3)

    monkeypatch.setattr(adapters.socket, "getaddrinfo", slow_getaddrinfo)
    with pytest.raises(ValueError, match="timed out"):
        real_lookup("smtp.example.com", 587, timeout=0.05)

    seen = {}

    def fake_lookup(host, port, timeout=5.0):
        seen["host"] = host
        seen["timeout"] = timeout
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("8.8.8.8", port))]

    def hang(*_a, **_k):
        raise AssertionError("SMTP lookup called socket.getaddrinfo directly")

    monkeypatch.setattr(adapters, "_getaddrinfo_with_timeout", fake_lookup)
    monkeypatch.setattr(adapters.socket, "getaddrinfo", hang)
    assert adapters._resolve_public_host("smtp.example.com", 587) == "8.8.8.8"
    assert seen == {"host": "smtp.example.com", "timeout": 5.0}

    class _FakeSMTP:
        def __init__(self, *_a, **_k):
            self.sock = None

        def ehlo(self):
            return None

        def starttls(self, context=None):
            time.sleep(0.2)

        def login(self, *_a, **_k):
            return None

        def send_message(self, *_a, **_k):
            return None

        def quit(self):
            return None

        def close(self):
            return None

    monkeypatch.setattr(adapters, "_PinnedSMTP", _FakeSMTP)
    with pytest.raises(ValueError, match="deadline"):
        adapters._smtp_send_pinned(
            smtp_ip="8.8.8.8",
            host="smtp.example.com",
            port=587,
            user="u",
            pw="p",
            msg=adapters.EmailMessage(),
            implicit_tls=False,
            deadline_sec=0.05,
        )
