"""Phase B/C/D Exit Gate Tests: Frappe/Odoo Modules, Encrypted Integrations Hub, Plugins, MCP & Website Studio."""
from __future__ import annotations


from app.automation_engine import process_pending_automation_runs
from app.db import query_one
from tests.conftest import get_csrf_from_html, login_as


def test_chatter_mentions_and_scheduled_activities(app, client):
    csrf = login_as(client, "owner@storyzenic.com", "StoryZenic!2026")
    # Post internal note mentioning @pm
    r_msg = client.post(
        "/api/chatter/lead/1/message",
        headers={"X-CSRF-Token": csrf},
        json={"body": "Please follow up @pm before Friday call."},
    )
    assert r_msg.status_code == 201
    msg = r_msg.get_json()["message"]
    assert msg["message_type"] == "mention"

    # Schedule activity & mark done
    r_act = client.post(
        "/api/chatter/lead/1/activity",
        headers={"X-CSRF-Token": csrf},
        json={"activity_type": "call", "summary": "Discovery scoping call", "due_date": "2026-12-10"},
    )
    assert r_act.status_code == 201
    aid = r_act.get_json()["activity"]["id"]

    r_done = client.post(f"/api/activities/{aid}/done", headers={"X-CSRF-Token": csrf}, json={})
    assert r_done.status_code == 200
    assert r_done.get_json()["activity"]["status"] == "done"

    r_feed = client.get("/api/chatter/lead/1")
    assert r_feed.status_code == 200
    assert len(r_feed.get_json()["messages"]) >= 2  # note + system done log


def test_automation_rules_trigger_idempotency_and_dead_letter(app, client):
    csrf = login_as(client, "owner@storyzenic.com", "StoryZenic!2026")
    # 1. Working rule: lead.created -> create_activity when budget >= 1000
    r_rule = client.post(
        "/api/automations/rules",
        headers={"X-CSRF-Token": csrf},
        json={
            "name": "High Budget Lead Follow-up",
            "trigger_event": "lead.created",
            "condition_json": {"field": "estimated_budget", "op": "gte", "value": 1000},
            "action_type": "create_activity",
            "action_config_json": {"activity_type": "follow_up", "summary": "High-value lead outreach"},
        },
    )
    assert r_rule.status_code == 201
    rule_id = r_rule.get_json()["rule"]["id"]

    r_lead = client.post(
        "/crm/api/leads",
        headers={"X-CSRF-Token": csrf},
        json={"lead_name": "Auto Trigger Creator", "estimated_budget": 3500, "currency": "USD", "idempotency_key": "auto-lead-1"},
    )
    assert r_lead.status_code == 201
    with app.app_context():
        runs = query_one("SELECT status FROM automation_runs WHERE rule_id = %s ORDER BY id DESC LIMIT 1", (rule_id,))
        assert runs is not None and runs["status"] == "succeeded"

    # 2. Retry -> dead_letter flow on failing webhook rule
    r_fail_rule = client.post(
        "/api/automations/rules",
        headers={"X-CSRF-Token": csrf},
        json={
            "name": "Dead Letter Webhook Test",
            "trigger_event": "lead.created",
            "condition_json": {"field": "lead_name", "op": "contains", "value": "FailWebhook"},
            "action_type": "webhook_post",
            "action_config_json": {"url": "https://example.invalid/hook", "force_fail": True},
        },
    )
    assert r_fail_rule.status_code == 201
    fail_rule_id = r_fail_rule.get_json()["rule"]["id"]

    client.post(
        "/crm/api/leads",
        headers={"X-CSRF-Token": csrf},
        json={"lead_name": "FailWebhook Creator", "estimated_budget": 500, "idempotency_key": "auto-lead-fail"},
    )
    with app.app_context():
        # Force next_retry_at due twice so retry_count hits 3 -> dead_letter
        from app.db import db_cursor
        with db_cursor(commit=True) as cur:
            cur.execute("UPDATE automation_runs SET next_retry_at = (NOW() AT TIME ZONE 'UTC') - INTERVAL '1 minute' WHERE rule_id = %s", (fail_rule_id,))
        process_pending_automation_runs()
        with db_cursor(commit=True) as cur:
            cur.execute("UPDATE automation_runs SET next_retry_at = (NOW() AT TIME ZONE 'UTC') - INTERVAL '1 minute' WHERE rule_id = %s", (fail_rule_id,))
        process_pending_automation_runs()
        run_row = query_one("SELECT status, retry_count FROM automation_runs WHERE rule_id = %s", (fail_rule_id,))
        assert run_row["status"] == "dead_letter"
        assert run_row["retry_count"] >= 3


def test_branded_pdfs_and_web_esign_immutability(app, client):
    csrf = login_as(client, "owner@storyzenic.com", "StoryZenic!2026")
    # Create lead + proposal
    r_lead = client.post(
        "/crm/api/leads",
        headers={"X-CSRF-Token": csrf},
        json={"lead_name": "ESign Creator", "brand_name": "ESign Media", "contact_email": "esign@example.com", "estimated_budget": 2000},
    )
    lead_id = r_lead.get_json()["lead"]["id"]
    r_prop = client.post(
        "/crm/api/proposals",
        headers={"X-CSRF-Token": csrf},
        json={"lead_id": lead_id, "title": "Q4 Retainer Proposal", "total_amount": 2000, "currency": "USD"},
    )
    prop_id = r_prop.get_json()["proposal"]["id"]

    # Check HTML Print & binary %PDF for Proposal
    assert client.get(f"/print/proposal/{prop_id}").status_code == 200
    pdf_prop = client.get(f"/pdf/proposal/{prop_id}.pdf")
    assert pdf_prop.status_code == 200
    assert pdf_prop.headers["Content-Type"].startswith("application/pdf")
    assert pdf_prop.data.startswith(b"%PDF")

    # Create E-Sign link
    r_es = client.post("/api/esign/create", headers={"X-CSRF-Token": csrf}, json={"entity_type": "proposal", "entity_id": prop_id})
    assert r_es.status_code == 201
    sign_url = r_es.get_json()["sign_url"]
    mailbox_code = r_es.get_json()["mailbox_code"]

    # Public client signs without ERP login
    client.get("/logout")
    pg = client.get(sign_url)
    assert pg.status_code == 200
    csrf_pub = get_csrf_from_html(pg.get_data(as_text=True))
    signed = client.post(sign_url, data={"csrf_token": csrf_pub, "signer_name": "Jordan Blake", "signature_note": "Agreed", "decision": "signed", "mailbox_code": mailbox_code})
    assert signed.status_code == 200
    assert "Jordan Blake" in signed.get_data(as_text=True)

    # Re-signing locked token returns 409
    replay = client.post(sign_url, data={"csrf_token": csrf_pub, "signer_name": "Tamper", "decision": "signed"})
    assert replay.status_code == 409

    # Check Invoice PDF + Payslip PDF
    login_as(client, "owner@storyzenic.com", "StoryZenic!2026")
    with app.app_context():
        inv = query_one("SELECT id FROM invoices ORDER BY id DESC LIMIT 1")
        ps = query_one("SELECT id FROM payslips ORDER BY id DESC LIMIT 1")
    if inv:
        inv_pdf = client.get(f"/pdf/invoice/{inv['id']}.pdf")
        assert inv_pdf.status_code == 200 and inv_pdf.data.startswith(b"%PDF")
    if ps:
        ps_pdf = client.get(f"/pdf/payslip/{ps['id']}.pdf")
        assert ps_pdf.status_code == 200 and ps_pdf.data.startswith(b"%PDF")


def test_helpdesk_wiki_leave_calendar_and_vendors_po_journal(app, client):
    # PM opens ticket on behalf of client, posts internal note, resolves ticket
    csrf_pm = login_as(client, "pm@storyzenic.com", "PM!2026")
    with app.app_context():
        cl = query_one("SELECT id FROM clients ORDER BY id LIMIT 1")
    r_tkt = client.post(
        "/helpdesk/api/tickets",
        headers={"X-CSRF-Token": csrf_pm},
        json={"client_id": cl["id"], "subject": "Caption Font Adjust", "priority": "high", "description": "Use Inter bold for hooks."},
    )
    assert r_tkt.status_code == 201
    tkt_id = r_tkt.get_json()["ticket"]["id"]

    # PM views /helpdesk, posts an internal note, resolves ticket
    assert client.get("/helpdesk").status_code == 200
    assert client.post(
        f"/helpdesk/api/tickets/{tkt_id}/reply",
        headers={"X-CSRF-Token": csrf_pm},
        json={"body": "Internal editor note only", "is_internal": True},
    ).status_code == 201
    assert client.post(
        f"/helpdesk/api/tickets/{tkt_id}/status",
        headers={"X-CSRF-Token": csrf_pm},
        json={"status": "resolved"},
    ).status_code == 200

    # Wiki loads EN & BN SOPs and accepts new revision
    wiki_pg = client.get("/wiki")
    assert wiki_pg.status_code == 200
    assert "sop-en-" in wiki_pg.get_data(as_text=True) or "SOP" in wiki_pg.get_data(as_text=True)
    assert client.post(
        "/wiki/api/pages",
        headers={"X-CSRF-Token": csrf_pm},
        json={"title": "Audio LUFS Guide", "slug": "audio-lufs-guide", "lang": "en", "content_md": "Target -14 LUFS."},
    ).status_code == 201

    # Leave Calendar + Dual-Control Shift Swap
    assert client.get("/leave-calendar").status_code == 200
    r_swap = client.post(
        "/attendance/api/shift-swaps",
        headers={"X-CSRF-Token": csrf_pm},
        json={"requester_id": 1, "swap_date": "2026-12-15", "target_shift_id": 1, "reason": "Late shoot"},
    )
    assert r_swap.status_code == 201
    swap_id = r_swap.get_json()["shift_swap"]["id"]
    # Self-approval rejected
    assert client.post(f"/attendance/api/shift-swaps/{swap_id}/decide", headers={"X-CSRF-Token": csrf_pm}, json={"decision": "approved"}).status_code == 403
    csrf_own = login_as(client, "owner@storyzenic.com", "StoryZenic!2026")
    assert client.post(f"/attendance/api/shift-swaps/{swap_id}/decide", headers={"X-CSRF-Token": csrf_own}, json={"decision": "approved"}).status_code == 200

    # Vendors + PO -> Post AP Bill -> Void PO keeps Trial Balance balanced (diff == 0.00)
    r_v = client.post("/vendors/api/vendors", headers={"X-CSRF-Token": csrf_own}, json={"name": "Motion Contractor", "vendor_type": "freelancer"})
    vid = r_v.get_json()["vendor"]["id"]
    r_po = client.post("/vendors/api/purchase-orders", headers={"X-CSRF-Token": csrf_own}, json={"vendor_id": vid, "description": "3D Intro Pack", "amount": 15000, "currency": "BDT"})
    po_id = r_po.get_json()["purchase_order"]["id"]
    # Dual-control: creator cannot post bill for their own PO
    assert client.post(f"/vendors/api/purchase-orders/{po_id}/post-bill", headers={"X-CSRF-Token": csrf_own}, json={}).status_code == 403
    csrf_acc = login_as(client, "accounts@storyzenic.com", "Accounts!2026")
    assert client.post(f"/vendors/api/purchase-orders/{po_id}/post-bill", headers={"X-CSRF-Token": csrf_acc}, json={}).status_code == 200
    csrf_own = login_as(client, "owner@storyzenic.com", "StoryZenic!2026")
    # Creator may not void their own billed PO, and a reason is mandatory (B-27)
    assert client.post(f"/vendors/api/purchase-orders/{po_id}/void", headers={"X-CSRF-Token": csrf_own}, json={"reason": "Duplicate PO"}).status_code == 403
    csrf_acc = login_as(client, "accounts@storyzenic.com", "Accounts!2026")
    assert client.post(f"/vendors/api/purchase-orders/{po_id}/void", headers={"X-CSRF-Token": csrf_acc}, json={}).status_code == 400
    assert client.post(f"/vendors/api/purchase-orders/{po_id}/void", headers={"X-CSRF-Token": csrf_acc}, json={"reason": "Duplicate PO"}).status_code == 200

    tb = client.get("/accounting/api/trial-balance").get_json()
    assert tb["difference"] == "0.00"


def test_encrypted_integrations_hub_plugins_and_mcp_rbac(app, client):
    csrf = login_as(client, "owner@storyzenic.com", "StoryZenic!2026")
    secret_val = "xoxb-super-secret-slack-987654"
    r_save = client.post(
        "/integrations/api/connections/slack",
        headers={"X-CSRF-Token": csrf},
        json={"is_enabled": True, "sandbox_mode": True, "config_json": {"default_channel": "#ops"}, "secrets": {"bot_token": secret_val}, "confirm_password": "StoryZenic!2026"},  # an earlier test may have left Slack live
    )
    assert r_save.status_code == 200
    assert secret_val not in r_save.get_data(as_text=True)

    # Confirm secret never leaks in /integrations HTML or /audit HTML
    integ_html = client.get("/integrations").get_data(as_text=True)
    assert secret_val not in integ_html
    assert "7654" in integ_html  # masked suffix
    audit_html = client.get("/audit").get_data(as_text=True)
    assert secret_val not in audit_html

    # Dry-run adapter tests (Slack, Discord, Email DNS, Drive, HubSpot, Framer replay)
    assert client.post("/integrations/api/connections/slack/test", headers={"X-CSRF-Token": csrf}, json={"dry_run": True}).status_code == 200
    assert client.post("/integrations/api/email/dns-check", headers={"X-CSRF-Token": csrf}, json={"domain": "storyzenic.com"}).status_code == 200
    assert client.post("/integrations/api/framer/replay", headers={"X-CSRF-Token": csrf}, json={}).status_code == 200

    # Custom plugins: reject unapproved handler, run allowlisted handler
    bad_plug = client.post(
        "/integrations/api/plugins",
        headers={"X-CSRF-Token": csrf},
        json={"name": "Unsafe", "handler_name": "eval_arbitrary_shell"},
    )
    assert bad_plug.status_code == 400
    good_plug = client.post(
        "/integrations/api/plugins",
        headers={"X-CSRF-Token": csrf},
        json={"name": "SLA Digest", "handler_name": "sla_digest_webhook", "is_enabled": True},
    )
    assert good_plug.status_code == 201
    pid = good_plug.get_json()["plugin"]["id"]
    assert client.post(f"/integrations/api/plugins/{pid}/run", headers={"X-CSRF-Token": csrf}, json={}).status_code == 200

    # MCP Server: issue owner token & editor token, verify RBAC & 401
    with app.app_context():
        owner_id = query_one("SELECT id FROM users WHERE email = 'owner@storyzenic.com'")["id"]
        editor_id = query_one("SELECT id FROM users WHERE email = 'editor@storyzenic.com'")["id"]

    tok_own = client.post("/integrations/api/mcp-tokens", headers={"X-CSRF-Token": csrf}, json={"label": "Owner Agent", "user_id": owner_id, "current_password": "StoryZenic!2026"}).get_json()["token"]
    tok_ed = client.post("/integrations/api/mcp-tokens", headers={"X-CSRF-Token": csrf}, json={"label": "Editor Agent", "user_id": editor_id}).get_json()["token"]

    assert client.post("/api/v1/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "initialize"}).status_code == 401
    r_tb = client.post("/api/v1/mcp", headers={"Authorization": f"Bearer {tok_own}"}, json={"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "get_trial_balance", "arguments": {}}})
    assert r_tb.status_code == 200
    assert r_tb.get_json()["result"]["content"][0]["json"]["difference"] == "0.00"

    # Editor token denied from get_trial_balance (RBAC 403)
    r_ed_deny = client.post("/api/v1/mcp", headers={"Authorization": f"Bearer {tok_ed}"}, json={"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "get_trial_balance", "arguments": {}}})
    assert r_ed_deny.status_code == 403


def test_website_studio_cms_public_api_and_lead_conversion(client):
    csrf = login_as(client, "owner@storyzenic.com", "StoryZenic!2026")
    assert client.get("/website").status_code == 200

    # Update Website Hero Settings
    r_ws = client.post(
        "/website/api/settings",
        headers={"X-CSRF-Token": csrf},
        json={"hero_headline": "Stories Cut to Scale Retention.", "default_theme": "dark", "hero_subheadline": "Updated from ERP"},
    )
    assert r_ws.status_code == 200

    # Create portfolio project, creator, service & testimonial
    assert client.post("/website/api/projects", headers={"X-CSRF-Token": csrf}, json={"title": "Case Study Alpha", "category": "ai-motion", "status": "published"}).status_code == 201
    assert client.post("/website/api/creators", headers={"X-CSRF-Token": csrf}, json={"name": "Test Creator", "handle": "@testcreator", "metric": "900K"}).status_code == 201
    assert client.post("/website/api/services", headers={"X-CSRF-Token": csrf}, json={"title": "YouTube Growth Retainer", "price_label": "$4,000/mo"}).status_code == 201
    assert client.post("/website/api/testimonials", headers={"X-CSRF-Token": csrf}, json={"author_name": "Creator CEO", "quote": "Best pacing in the industry."}).status_code == 201

    # Public Headless JSON API + Contact submission (no login required, CORS enabled)
    client.get("/logout")
    pub_settings = client.get("/api/public/v1/website/settings")
    assert pub_settings.status_code == 200
    assert pub_settings.get_json()["settings"]["hero_headline"] == "Stories Cut to Scale Retention."
    assert pub_settings.headers.get("Access-Control-Allow-Origin")
    assert len(client.get("/api/public/v1/website/portfolio").get_json()["projects"]) >= 5
    assert len(client.get("/api/public/v1/website/creators").get_json()["creators"]) >= 5
    assert len(client.get("/api/public/v1/website/services").get_json()["services"]) >= 3
    assert len(client.get("/api/public/v1/website/testimonials").get_json()["testimonials"]) >= 2

    sub = client.post(
        "/api/public/v1/website/contact",
        json={"name": "Inbound Founder", "email": "founder@saas.example", "projectType": "SaaS Motion", "brief": "Looking for weekly SaaS demo and launch videos."},
    )
    assert sub.status_code == 201
    sub_id = sub.get_json()["submission_id"]

    # Convert submission -> CRM Lead + test bridge triggers
    csrf_bd = login_as(client, "bd@storyzenic.com", "BD!2026")
    conv = client.post(f"/website/api/submissions/{sub_id}/convert-lead", headers={"X-CSRF-Token": csrf_bd}, json={})
    assert conv.status_code == 201
    assert client.post("/website/api/bridge/indexnow", headers={"X-CSRF-Token": csrf_bd}, json={}).status_code == 403
    client.get("/logout")
    csrf_owner = login_as(client, "owner@storyzenic.com", "StoryZenic!2026")
    assert client.post("/website/api/bridge/indexnow", headers={"X-CSRF-Token": csrf_owner}, json={}).status_code == 200
