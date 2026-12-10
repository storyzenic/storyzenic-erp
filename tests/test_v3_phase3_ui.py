"""ERP v3 Phase 3: Public /site Get-a-call + UTM prefill, Integrations Calendly panel, Calendar & CRM Meetings UI & CSP."""
from __future__ import annotations

import re

from app.db import db_cursor
from tests.conftest import login_as


INLINE_ON_ATTR_RE = re.compile(r"\bon[a-z]+\s*=", re.IGNORECASE)


def test_public_site_get_a_call_and_post_contact_prefill(app, client):
    csrf = login_as(client, "owner@storyzenic.com", "StoryZenic!2026")
    # Configure Calendly scheduling URL in Integrations Hub
    r_conn = client.post(
        "/integrations/api/calendly/connect",
        json={
            "scheduling_url": "https://calendly.com/storyzenic/discovery-call",
            "organization_uri": "https://api.calendly.com/organizations/org-sz-1",
            "is_enabled": True,
            "sandbox_mode": True,
        },
        headers={"X-CSRF-Token": csrf},
    )
    assert r_conn.status_code == 200
    d_conn = r_conn.get_json()
    assert d_conn["ok"] is True
    assert d_conn["webhook_url"].endswith("/api/v1/webhooks/calendly")

    # Public /site renders "Get a call" linking to configured Calendly URL (D9: no ERP self-hosted slot picker)
    r_site = client.get("/site?utm_source=youtube&utm_campaign=fall26")
    assert r_site.status_code == 200
    html = r_site.get_data(as_text=True)
    assert "Get a call" in html
    assert "https://calendly.com/storyzenic/discovery-call" in html
    assert not INLINE_ON_ATTR_RE.search(html)

    # Contact submission returns calendly_url so static/js/site.js builds "Book a call now" with name/email/utm_* prefill
    r_contact = client.post(
        "/api/public/v1/website/contact",
        json={
            "name": "Nadia Karim",
            "email": "nadia@creatorhub.io",
            "projectType": "YouTube Retainer",
            "brief": "Need weekly 2 longform cuts.",
            "utm_source": "youtube",
            "utm_campaign": "fall26",
        },
    )
    assert r_contact.status_code == 201
    d_contact = r_contact.get_json()
    assert d_contact["ok"] is True
    assert d_contact["calendly_url"] == "https://calendly.com/storyzenic/discovery-call"

    # External script site.js contains Book a call now & UTM prefill
    r_js = client.get("/static/js/site.js")
    assert r_js.status_code == 200
    js = r_js.get_data(as_text=True)
    assert "Book a call now" in js
    assert "utm_source" in js


def test_integrations_calendar_and_crm_meetings_ui_csp_clean(app, client):
    login_as(client, "owner@storyzenic.com", "StoryZenic!2026")

    with app.app_context(), db_cursor(commit=True) as cur:
        cur.execute(
            """
            INSERT INTO meetings (provider, external_uri, title, event_type_name, starts_at, ends_at, status, join_url)
            VALUES ('calendly', 'https://api.calendly.com/scheduled_events/ui-check-1',
                    'Strategy Call: UI Test', 'Strategy Call', NOW() + INTERVAL '2 hours', NOW() + INTERVAL '3 hours', 'scheduled', 'https://meet.google.com/ui-test-1')
            ON CONFLICT (provider, external_uri) DO NOTHING
            """
        )

    for path, expected in (
        ("/integrations", ("calendly-webhook-panel", "/api/v1/webhooks/calendly", "Connect Calendly Webhook")),
        ("/calendar", ('value="meetings"', "Meetings")),
        ("/crm/meetings", ("CRM MEETINGS", "Strategy Call", "Log Outcome")),
    ):
        resp = client.get(path)
        assert resp.status_code == 200, path
        html = resp.get_data(as_text=True)
        for token in expected:
            assert token in html, (path, token)
        html_no_scripts = re.sub(r"<script\b[^>]*>.*?</script>", "", html, flags=re.S | re.I)
        assert not INLINE_ON_ATTR_RE.search(html_no_scripts), f"Inline on* attribute found in {path}"
        for tag in re.findall(r"<script\b[^>]*>", html, re.IGNORECASE):
            if "src=" not in tag:
                assert 'nonce="' in tag, f"Script missing CSP nonce in {path}: {tag}"

    # /calendar/api/events returns meetings layer
    ev_resp = client.get("/calendar/api/events?layers=studio,meetings")
    assert ev_resp.status_code == 200
    events = ev_resp.get_json()["events"]
    assert any(e["layer"] == "meetings" and "Strategy Call" in e["title"] for e in events)
