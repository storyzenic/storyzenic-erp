"""Phases 2-5 E2E Tests: Command Center, Zero-Hardcode Settings, Website Visual Canvas, /site Host Isolation & Live OAuth Gateway."""
from __future__ import annotations

from datetime import timedelta
import re

from app.adapters import PROVIDER_CATALOG, refresh_expiring_oauth_tokens
from app.db import db_cursor, query_one
from app.utils import utc_now
from tests.conftest import get_csrf_from_html, login_as


def test_command_center_layout_persistence_and_search(client):
    csrf = login_as(client, "owner@storyzenic.com", "StoryZenic!2026")
    r_home = client.get("/")
    assert r_home.status_code == 200
    assert "Studio Command Center" in r_home.get_data(as_text=True)

    # Customize widget order and toggle visibility
    widgets = [
        {"id": "charts", "label": "Pipeline & Revenue Charts", "enabled": True},
        {"id": "kpis", "label": "Studio KPI Telemetry", "enabled": False},
    ]
    r_save = client.post("/api/dashboard/layout", headers={"X-CSRF-Token": csrf}, json={"widgets": widgets})
    assert r_save.status_code == 200
    assert r_save.get_json()["layout"]["widgets"][0]["id"] == "charts"

    # Search leads/clients via Command Palette backend
    r_q = client.get("/api/command/search?q=Financially")
    assert r_q.status_code == 200
    assert any("Financially" in item["label"] for item in r_q.get_json()["results"])


def test_zero_hardcode_module_settings_custom_fields_and_live_behavior(client):
    csrf = login_as(client, "owner@storyzenic.com", "StoryZenic!2026")

    # Helpdesk dynamic SLA hours overrides hardcoded defaults
    r_set = client.post(
        "/settings/api/helpdesk",
        headers={"X-CSRF-Token": csrf},
        json={"settings": {"priority_slas_hours": {"urgent": 2, "high": 6, "normal": 18, "low": 48}}},
    )
    assert r_set.status_code == 200

    r_tkt = client.post(
        "/helpdesk/api/tickets",
        headers={"X-CSRF-Token": csrf},
        json={"client_id": 1, "priority": "urgent", "subject": "Dynamic SLA Ticket", "description": "Verifying 2h SLA from DB."},
    )
    assert r_tkt.status_code == 201
    assert r_tkt.get_json()["ticket"]["sla_hours"] == 2

    # Custom fields creation + entity value persistence
    r_cf = client.post(
        "/settings/api/custom-fields",
        headers={"X-CSRF-Token": csrf},
        json={"entity_type": "lead", "label": "Monthly Ad Spend", "field_type": "number"},
    )
    assert r_cf.status_code == 201
    fkey = r_cf.get_json()["field"]["field_key"]

    r_cv = client.post(
        "/settings/api/custom-fields/lead/1",
        headers={"X-CSRF-Token": csrf},
        json={"values": {fkey: "12000"}},
    )
    assert r_cv.status_code == 200
    assert r_cv.get_json()["values"][fkey] == "12000"


def test_website_visual_canvas_publish_rollback_and_host_isolation(client):
    csrf = login_as(client, "owner@storyzenic.com", "StoryZenic!2026")
    assert client.get("/website/editor").status_code == 200

    # Save Draft -> Preview shows draft, Live /site stays unchanged until Publish
    r_draft = client.post(
        "/website/api/editor/draft",
        headers={"X-CSRF-Token": csrf},
        json={
            "hero_headline": "Draft Cut Headline",
            "animation_json": {"reveal_preset": "scale-reveal", "duration_ms": 600, "delay_ms": 20, "stagger_ms": 50, "easing": "ease-out", "glow_intensity": 0.7, "gradient_angle": 90, "parallax_strength": 10},
        },
    )
    assert r_draft.status_code == 200
    assert "Draft Cut Headline" in client.get("/site?preview=draft").get_data(as_text=True)

    # Publish v1 -> then Publish v2 -> Rollback to v1
    p1 = client.post("/website/api/editor/publish", headers={"X-CSRF-Token": csrf}, json={"hero_headline": "Live Version One", "note": "Release v1"})
    assert p1.status_code == 200
    v1 = p1.get_json()["version"]

    p2 = client.post("/website/api/editor/publish", headers={"X-CSRF-Token": csrf}, json={"hero_headline": "Live Version Two", "note": "Release v2"})
    assert p2.status_code == 200
    assert "Live Version Two" in client.get("/site").get_data(as_text=True)

    rev1_id = None
    with client.application.app_context():
        rev1_id = query_one("SELECT id FROM website_revisions WHERE version_number = %s", (v1,))["id"]
    rb = client.post(f"/website/api/revisions/{rev1_id}/rollback", headers={"X-CSRF-Token": csrf}, json={})
    assert rb.status_code == 200
    assert "Live Version One" in client.get("/site").get_data(as_text=True)

    # Strict Same-Server Host Isolation: storyzenic.com serves public site on /, blocks internal ERP routes
    client.get("/logout")
    pub_root = client.get("/", headers={"Host": "storyzenic.com"})
    assert pub_root.status_code == 200
    assert "Live Version One" in pub_root.get_data(as_text=True)
    assert client.get("/crm", headers={"Host": "storyzenic.com"}).status_code == 404
    assert client.get("/admin", headers={"Host": "www.storyzenic.com"}).status_code == 404


def test_vast_provider_library_and_live_oauth2_gateway_flow(app, client):
    assert len(PROVIDER_CATALOG) >= 35
    login_as(client, "owner@storyzenic.com", "StoryZenic!2026")
    integ_page = client.get("/integrations")
    assert integ_page.status_code == 200
    assert "HubSpot CRM" in integ_page.get_data(as_text=True)
    assert "Stripe" in integ_page.get_data(as_text=True)

    # Start OAuth2 browser flow -> redirects to local gateway consent screen
    r_start = client.get("/integrations/oauth/slack/start", follow_redirects=False)
    assert r_start.status_code == 302
    gateway_url = r_start.headers["Location"]
    assert "/integrations/oauth/gateway/slack" in gateway_url

    consent = client.get(gateway_url)
    assert consent.status_code == 200
    html = consent.get_data(as_text=True)
    m_state = re.search(r'name="state" value="([^"]+)"', html)
    assert m_state is not None
    state_val = m_state.group(1)
    csrf_consent = get_csrf_from_html(html)

    # Submit Authorize -> callback redirects to /integrations?connected=slack
    r_auth = client.post(
        "/integrations/oauth/gateway/slack",
        data={"csrf_token": csrf_consent, "state": state_val, "decision": "allow", "account_label": "Studio Slack Ops"},
        follow_redirects=True,
    )
    assert r_auth.status_code == 200
    body = r_auth.get_data(as_text=True)
    assert "Studio Slack Ops" in body
    assert "szoauth_slack_" not in body  # Encrypted access_token never exposed in HTML!

    # Replay callback with same state fails CSRF check (403)
    replay = client.get(f"/integrations/oauth/slack/callback?code=fake&state={state_val}")
    assert replay.status_code == 403

    # Verify auto-refresh works cleanly on expiring token
    with app.app_context():
        with db_cursor(commit=True) as cur:
            cur.execute("UPDATE integration_connections SET token_expires_at = %s WHERE provider = 'slack'", (utc_now() + timedelta(minutes=2),))
        refreshed = refresh_expiring_oauth_tokens()
        assert refreshed >= 1
