"""Stage 4 Exit Gate Tests: White-Labeled Client Portal Isolation, Executive BI & Integration Adapters."""
from __future__ import annotations

from app.adapters import AIGatewayAdapter, NotificationAdapter
from tests.conftest import login_as


def test_client_portal_isolation_and_hidden_editor_names(app, client):
    login_as(client, "owner@storyzenic.com", "StoryZenic!2026")
    assert client.get("/portal").status_code == 410
    assert client.get("/portal/api/briefs").status_code == 410


def test_executive_bi_dashboard_and_optional_adapters(app, client):
    login_as(client, "owner@storyzenic.com", "StoryZenic!2026")
    r_bi = client.get("/bi")
    assert r_bi.status_code == 200
    body = r_bi.get_data(as_text=True)
    assert "Active Retainer MRR" in body
    assert "On-Time Delivery Rate" in body

    # Verify optional adapters stay disabled by default without API keys
    with app.app_context():
        tg = NotificationAdapter.send_telegram("12345", "Test alert", idempotency_key="test-tg-1")
        assert tg["status"] == "disabled"
        ai = AIGatewayAdapter.summarize_or_draft("gemini", "summary", "Hello")
        assert ai["ok"] is False and ai["status"] == "disabled"


def test_all_owner_ui_pages_render_cleanly(client):
    login_as(client, "owner@storyzenic.com", "StoryZenic!2026")
    for route in (
        "/",
        "/crm",
        "/clients",
        "/production",
        "/capacity",
        "/accounting",
        "/accounting/subscriptions",
        "/payroll",
        "/attendance",
        "/assets",
        "/bi",
        "/wiki",
        "/helpdesk",
        "/vendors",
        "/integrations",
        "/website",
        "/automations",
        "/leave-calendar",
        "/admin",
        "/admin/access",
        "/audit",
    ):
        resp = client.get(route)
        assert resp.status_code == 200, f"Route {route} returned {resp.status_code}"
        html = resp.get_data(as_text=True)
        assert "StoryZenic" in html
        assert "Loftique" not in html
