"""Verification suite for Navigation Overhaul, Unified Settings Hub, Deep Sub-Modules, & Master Calendar."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from app.db import query_one
from tests.conftest import login_as


def test_navigation_api_and_balanced_command_center(client):
    login_as(client, "owner@storyzenic.com", "StoryZenic!2026")
    nav = client.get("/api/nav").get_json()
    assert nav["can_settings"] is True
    assert any(it["key"] == "calendar" and it["link"] == "/calendar" for it in nav["items"])

    notifs = client.get("/api/notifications")
    assert notifs.status_code == 200
    n_json = notifs.get_json()
    assert "pending_approvals" in n_json
    assert "sla_alerts" in n_json

    dash = client.get("/")
    assert dash.status_code == 200
    html = dash.get_data(as_text=True)
    assert "sz-grid-5" in html
    assert "Quick Jump (Ctrl+K)" not in html


def test_unified_settings_hub_rbac_custom_fields_and_export(client):
    # Editor & BD must be denied /settings (403)
    login_as(client, "editor@storyzenic.com", "Editor!2026")
    assert client.get("/settings").status_code == 403
    assert client.get("/settings/export.json").status_code == 403

    csrf = login_as(client, "owner@storyzenic.com", "StoryZenic!2026")
    assert client.get("/settings").status_code == 200

    # Save Organization Profile
    org_res = client.post(
        "/settings/api/organization",
        headers={"X-CSRF-Token": csrf},
        json={"company_name": "StoryZenic Studio Ltd", "legal_address": "Dhaka 1212, Bangladesh", "primary_domain": "storyzenic.com"},
    )
    assert org_res.status_code == 200
    assert org_res.get_json()["organization_profile"]["company_name"] == "StoryZenic Studio Ltd"

    # Custom Field Studio CRUD + toggle (including Contract entity_type)
    cf_res = client.post(
        "/settings/api/custom-fields",
        headers={"X-CSRF-Token": csrf},
        json={"entity_type": "contract", "label": "NDA Tier", "field_type": "select", "options_json": ["Standard", "Strict"], "is_required": False},
    )
    assert cf_res.status_code == 201
    fid = cf_res.get_json()["field"]["id"]

    tog = client.post(f"/settings/api/custom-fields/{fid}/toggle", headers={"X-CSRF-Token": csrf}, json={})
    assert tog.status_code == 200
    assert tog.get_json()["field"]["is_active"] is False

    # Config snapshot JSON export
    exp = client.get("/settings/export.json")
    assert exp.status_code == 200
    snap = exp.get_json()
    assert "module_settings" in snap
    assert "custom_field_definitions" in snap


def test_deep_submodule_tabs_and_crm_bulk_assign(app, client):
    csrf = login_as(client, "owner@storyzenic.com", "StoryZenic!2026")
    for route, marker in (
        ("/crm", "Lead Sources &amp; Rules"),
        ("/clients", "Retainer Burn &amp; Credits"),
        ("/production", "Deliverable Templates"),
        ("/accounting", "Overview &amp; Cashflow"),
        ("/payroll", "Monthly Payroll Runs"),
        ("/attendance", "Overtime Summary"),
        ("/assets", "Handover &amp; Maintenance Logs"),
        ("/helpdesk", "SLA Watch / Urgent"),
        ("/wiki", "Side-by-Side EN/BN"),
    ):
        r = client.get(route)
        assert r.status_code == 200, f"{route} failed"
        assert marker in r.get_data(as_text=True), f"Missing {marker} on {route}"

    with app.app_context():
        lead = query_one("SELECT id FROM leads LIMIT 1")
        owner = query_one("SELECT id FROM users WHERE email = 'owner@storyzenic.com'")
    ba = client.post(
        "/crm/api/leads/bulk-assign",
        headers={"X-CSRF-Token": csrf},
        json={"lead_ids": [lead["id"]], "owner_id": owner["id"]},
    )
    assert ba.status_code == 200
    assert ba.get_json()["updated"] == 1


def test_master_calendar_crud_role_isolation_ics_and_mcp(app, client):
    csrf_owner = login_as(client, "owner@storyzenic.com", "StoryZenic!2026")
    assert client.get("/calendar").status_code == 200

    # Create open invoice due inside calendar window via accounting API so finance layer is populated with valid JE
    with app.app_context():
        cl = query_one("SELECT id FROM clients LIMIT 1")
    due_str = (datetime.now(timezone.utc).date() + timedelta(days=3)).isoformat()
    r_cal_inv = client.post(
        "/accounting/api/invoices",
        headers={"X-CSRF-Token": csrf_owner},
        json={"client_id": cl["id"], "currency": "USD", "total_amount": 500, "milestone_type": "retainer", "due_date": due_str, "description": "Calendar Finance Layer Test"},
    )
    assert r_cal_inv.status_code == 201

    t0 = (datetime.now(timezone.utc) + timedelta(days=1)).replace(microsecond=0)
    ev_res = client.post(
        "/calendar/api/events",
        headers={"X-CSRF-Token": csrf_owner},
        json={"title": "Q4 Creator Workshop", "category": "client_shoot", "start_at": t0.isoformat(), "end_at": (t0 + timedelta(hours=2)).isoformat()},
    )
    assert ev_res.status_code == 201
    ev_id = ev_res.get_json()["event"]["id"]

    # Update & verify owner sees both studio & finance events
    upd = client.post(f"/calendar/api/events/{ev_id}", headers={"X-CSRF-Token": csrf_owner}, json={"title": "Q4 Creator Workshop v2"})
    assert upd.status_code == 200
    assert upd.get_json()["event"]["title"] == "Q4 Creator Workshop v2"

    owner_evs = client.get("/calendar/api/events").get_json()["events"]
    assert any(e["title"] == "Q4 Creator Workshop v2" for e in owner_evs)
    assert any(e["layer"] == "finance" for e in owner_evs)

    # Export ICS & tokenized feed
    ics = client.get("/calendar/export.ics")
    assert ics.status_code == 200
    ics_txt = ics.get_data(as_text=True)
    assert "BEGIN:VCALENDAR" in ics_txt
    assert "Q4 Creator Workshop v2" in ics_txt

    tok_feed = client.post("/calendar/api/feed-token", headers={"X-CSRF-Token": csrf_owner}, json={})
    assert tok_feed.status_code == 200
    feed_resp = client.get(tok_feed.get_json()["feed_url"])
    assert feed_resp.status_code == 200
    assert "BEGIN:VEVENT" in feed_resp.get_data(as_text=True)

    # Role Isolation: Editor MUST NOT see finance events (Invoice due / Sub renewal)
    login_as(client, "editor@storyzenic.com", "Editor!2026")
    ed_evs = client.get("/calendar/api/events").get_json()["events"]
    assert not any(e["layer"] == "finance" for e in ed_evs)

    # MCP Calendar Tools verification
    csrf_owner = login_as(client, "owner@storyzenic.com", "StoryZenic!2026")
    with app.app_context():
        owner = query_one("SELECT id FROM users WHERE email = 'owner@storyzenic.com'")
    mcp_tok = client.post("/integrations/api/mcp-tokens", headers={"X-CSRF-Token": csrf_owner}, json={"label": "Cal Bot", "user_id": owner["id"], "current_password": "StoryZenic!2026", "allowed_tools": ["create_calendar_event", "list_calendar_events"]}).get_json()["token"]
    m_hdr = {"Authorization": f"Bearer {mcp_tok}"}

    c_ev = client.post(
        "/api/v1/mcp",
        json={"jsonrpc": "2.0", "id": 10, "method": "tools/call", "params": {"name": "create_calendar_event", "arguments": {"title": "MCP Standup", "start_at": t0.isoformat()}}},
        headers=m_hdr,
    )
    assert c_ev.status_code == 200
    assert c_ev.get_json()["result"]["content"][0]["json"]["created"] is True

    l_ev = client.post(
        "/api/v1/mcp",
        json={"jsonrpc": "2.0", "id": 11, "method": "tools/call", "params": {"name": "list_calendar_events", "arguments": {"days_ahead": 14}}},
        headers=m_hdr,
    )
    assert l_ev.status_code == 200
    assert any(e["title"]["untrusted_text"] == "MCP Standup" for e in l_ev.get_json()["result"]["content"][0]["json"]["events"])
