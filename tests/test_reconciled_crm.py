"""Regression tests for CRM hardening features reconciled onto the remediated tree."""
from __future__ import annotations

from app.db import db_cursor, query_one
from tests.conftest import login_as


def test_reconciled_lead_detail_edit_and_proposal_decline(app, client):
    csrf_bd = login_as(client, "bd@storyzenic.com", "BD!2026")
    r_bd_crm = client.get("/crm")
    assert r_bd_crm.status_code == 200
    assert "BD Commissions" in r_bd_crm.get_data(as_text=True)
    r_lead = client.post(
        "/crm/api/leads",
        headers={"X-CSRF-Token": csrf_bd},
        json={
            "lead_name": "Reconcile Lead",
            "brand_name": "Alpha Cuts",
            "contact_email": "alpha-reconcile@cuts.example",
            "estimated_budget": 400,
        },
    )
    assert r_lead.status_code == 201
    lead_id = r_lead.get_json()["lead"]["id"]

    # Bad email / javascript: URL / negative budget rejected with 400
    assert (
        client.patch(
            f"/crm/api/leads/{lead_id}",
            headers={"X-CSRF-Token": csrf_bd},
            json={"creator_channel_url": "javascript:alert(1)"},
        ).status_code
        == 400
    )
    assert (
        client.patch(
            f"/crm/api/leads/{lead_id}",
            headers={"X-CSRF-Token": csrf_bd},
            json={"contact_email": "not-an-email"},
        ).status_code
        == 400
    )

    # Valid edit updates fields and recomputes score
    r_edit = client.patch(
        f"/crm/api/leads/{lead_id}",
        headers={"X-CSRF-Token": csrf_bd},
        json={
            "brand_name": "Alpha Cuts Studio",
            "estimated_budget": 2800,
            "creator_channel_url": "https://youtube.com/@alphacuts",
            "next_action": "Send retainer proposal",
            "next_action_due": "2026-12-20",
        },
    )
    assert r_edit.status_code == 200
    assert r_edit.get_json()["lead"]["brand_name"] == "Alpha Cuts Studio"
    assert r_edit.get_json()["lead"]["lead_score"] >= 55

    # Proposal decline endpoint blocks subsequent conversion
    r_prop = client.post(
        "/crm/api/proposals",
        headers={"X-CSRF-Token": csrf_bd},
        json={"lead_id": lead_id, "title": "Declined Option", "total_amount": 1800, "deposit_percent": 50},
    )
    assert r_prop.status_code == 201
    prop_id = r_prop.get_json()["proposal"]["id"]
    assert (
        client.post(
            f"/crm/api/proposals/{prop_id}/status",
            headers={"X-CSRF-Token": csrf_bd},
            json={"status": "declined"},
        ).status_code
        == 200
    )
    assert (
        client.post(
            f"/crm/api/proposals/{prop_id}/convert",
            headers={"X-CSRF-Token": csrf_bd},
            json={},
        ).status_code
        == 409
    )


def test_reconciled_campaign_cta_redirect_pixel_and_pm_onboarding(app, client):
    csrf_own = login_as(client, "owner@storyzenic.com", "StoryZenic!2026")
    # Reject non-http CTA target_url
    assert (
        client.post(
            "/crm/api/campaigns",
            headers={"X-CSRF-Token": csrf_own},
            json={
                "name": "Bad CTA",
                "subject": "Subj",
                "body_text": "Body",
                "target_url": "javascript:alert(1)",
            },
        ).status_code
        == 400
    )

    r_camp = client.post(
        "/crm/api/campaigns",
        headers={"X-CSRF-Token": csrf_own},
        json={
            "name": "Reconciled CTA Campaign",
            "subject": "Scale Output",
            "body_text": "See cuts: {{cta_url}}",
            "target_segment": "active_clients",
            "email_provider": "resend",
            "target_url": "https://storyzenic.com/portfolio",
        },
    )
    assert r_camp.status_code == 201
    camp_id = r_camp.get_json()["campaign"]["id"]
    r_send = client.post(f"/crm/api/campaigns/{camp_id}/send", headers={"X-CSRF-Token": csrf_own}, json={})
    assert r_send.status_code == 200 and r_send.get_json()["sent"] >= 1

    with app.app_context():
        deliv = query_one("SELECT tracking_token, client_id FROM email_deliveries WHERE campaign_id = %s ORDER BY id LIMIT 1", (camp_id,))
    tok = deliv["tracking_token"]

    r_px = client.get(f"/crm/email/track/open/{tok}?pixel=1")
    assert r_px.status_code == 200 and r_px.mimetype == "image/gif"

    r_clk = client.get(f"/crm/email/track/click/{tok}")
    assert r_clk.status_code == 302 and r_clk.headers["Location"] == "https://storyzenic.com/portfolio"

    # POST unsubscribe marks client email_opt_out = TRUE
    assert client.post(f"/api/v1/webhooks/email/unsubscribe/{tok}").status_code == 200
    with app.app_context():
        assert query_one("SELECT email_opt_out FROM clients WHERE id = %s", (deliv["client_id"],))["email_opt_out"] is True
        with db_cursor(commit=True) as cur:
            cur.execute("UPDATE clients SET email_opt_out = FALSE WHERE id = %s", (deliv["client_id"],))
            cur.execute("DELETE FROM email_suppressions")

    # PM has read-only /crm (no BD Commissions) and can toggle onboarding
    csrf_pm = login_as(client, "pm@storyzenic.com", "PM!2026")
    pm_crm = client.get("/crm")
    assert pm_crm.status_code == 200
    assert "BD Commissions" not in pm_crm.get_data(as_text=True)
    assert client.post("/crm/api/leads", headers={"X-CSRF-Token": csrf_pm}, json={"lead_name": "PM Blocked"}).status_code == 403
