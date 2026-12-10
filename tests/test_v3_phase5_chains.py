"""ERP v3 Phase 5 Exit Tests: Automation v2 Playbooks (Chains A-D), CRM v3 APIs, AI Read-Only Q&A, Overview & CEO Report."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from tests.conftest import login_as
from tests.v3p0_support import BD, EDITOR, OWNER, PM


def _h(csrf: str) -> dict[str, str]:
    return {"X-CSRF-Token": csrf}


ALL_CHAINS_ON = {"chain_a": True, "chain_b": True, "chain_c": True, "chain_d": True}


@pytest.fixture(autouse=True)
def _playbooks_on(monkeypatch):
    """Chains ship disabled (ADR-051); these tests exercise them with every chain switched on.

    Patched at read time (get_setting resolves through get_module_settings) so no stored setting leaks to other tests.
    """
    import app.settings_engine as se

    real = se.get_module_settings

    def _with_chains_on(module_key: str):
        cfg = real(module_key)
        if module_key == "automations":
            cfg["playbooks_enabled"] = dict(ALL_CHAINS_ON)
        return cfg

    monkeypatch.setattr(se, "get_module_settings", _with_chains_on)


def _uid(email: str) -> int:
    from app.db import query_one

    return int(query_one("SELECT id FROM users WHERE email = %s", (email,))["id"])


def test_crm_ui_flag_settings_and_sales_nav(app, client, monkeypatch):
    from app.crm_service import crm_ui_mode, is_crm_v3
    from app.nav_v3 import grouped_nav
    from app.settings_engine import IMMEDIATE_MODULE_SETTINGS, get_setting, unclassified_module_settings

    monkeypatch.delenv("CRM_UI", raising=False)
    assert crm_ui_mode() == "v2"
    assert is_crm_v3() is False

    monkeypatch.setenv("CRM_UI", "v3")
    assert crm_ui_mode() == "v3"
    assert is_crm_v3() is True

    assert ("onboarding", "start_on") in IMMEDIATE_MODULE_SETTINGS
    assert unclassified_module_settings() == set()
    with app.app_context():
        assert get_setting("onboarding", "start_on") == "deposit"
        from app.db import query_one

        owner_row = query_one("SELECT u.*, r.code AS role_code, r.is_superadmin, r.requires_mfa AS role_requires_mfa, r.archived_at AS role_archived_at FROM users u LEFT JOIN roles r ON r.id = u.role_id WHERE u.email = %s", (OWNER[0],))
        groups = grouped_nav(owner_row)
        sales = next(g for g in groups if g["group"] == "Sales")
        sales_titles = [it["title"] for it in sales["items"]]
        assert "Deals" in sales_titles and "Proposals" in sales_titles and "Leads" not in sales_titles

    r = client.get("/login")
    assert r.status_code == 200


def test_automation_v2_phase5_triggers_actions_and_forbidden(app):
    from app.automation_engine import (
        FORBIDDEN_AUTOMATION_ACTIONS,
        SUPPORTED_ACTIONS,
        SUPPORTED_TRIGGERS,
        TRIGGER_FIELD_ALLOWLIST,
        validate_v2_rule_document,
    )

    expected_triggers = {
        "deliverable.status_changed", "deal.won", "deal.lost", "proposal.signed",
        "meeting.booked", "meeting.canceled", "meeting.no_show", "meeting.ended",
        "payment.received", "task.stale", "client.feedback_overdue", "timer.forgotten",
        "points.tier_reached", "month.attendance_closed",
    }
    assert expected_triggers.issubset(set(SUPPORTED_TRIGGERS))

    expected_actions = {
        "project.create_from_template", "task.suggest_assignee", "task.assign",
        "meeting.create_prep_task", "email.draft", "invoice.draft_line",
        "payroll.prepare_run", "report.weekly_ceo",
    }
    assert expected_actions.issubset(set(SUPPORTED_ACTIONS))

    for trig in expected_triggers:
        assert trig in TRIGGER_FIELD_ALLOWLIST
        for path in TRIGGER_FIELD_ALLOWLIST[trig]:
            for bad in ("_bdt", "salary", "encrypted", "nid", "reason"):
                assert bad not in path.lower()

    validate_v2_rule_document({
        "trigger_event": "proposal.signed",
        "condition_json": {"field": "billing_type", "op": "eq", "value": "retainer"},
        "actions_json": [
            {"type": "project.create_from_template", "config": {}},
            {"type": "email.draft", "config": {"template_kind": "welcome_kickoff"}},
        ],
    })

    for forbidden in ("approve_invoice", "pay_invoice", "void_invoice", "void_journal", "edit_pay_profile", "edit_bank_details", "send_money"):
        assert forbidden in FORBIDDEN_AUTOMATION_ACTIONS
        with pytest.raises(ValueError):
            validate_v2_rule_document({
                "trigger_event": "deal.won",
                "condition_json": {},
                "actions_json": [{"type": forbidden, "config": {}}],
            })


def test_deal_board_move_record_view_call_log_and_csv_export(app, client, monkeypatch):
    monkeypatch.setenv("CRM_UI", "v3")
    csrf = login_as(client, *BD)

    # Create organization + deal without next_action / budget
    r_org = client.post("/crm/api/organizations", headers=_h(csrf), json={"name": "P5 Creator Studio", "kind": "creator", "primary_domain": "p5creator.example"})
    assert r_org.status_code == 201
    org_id = r_org.get_json()["organization"]["id"]

    r_deal = client.post("/crm/api/leads", headers=_h(csrf), json={
        "lead_name": "P5 Deal Lead",
        "brand_name": "P5 Creator Studio",
        "contact_email": "p5deal@p5creator.example",
        "estimated_budget": 0,
    })
    assert r_deal.status_code == 201
    deal_id = r_deal.get_json()["lead"]["id"]

    # Board shows missing_next_action flag
    rb = client.get("/crm/api/v3/deals/board")
    assert rb.status_code == 200
    board_data = rb.get_json()
    deal_card = next(d for d in board_data["deals"] if d["id"] == deal_id)
    assert deal_card["missing_next_action"] is True

    # Moving to 'proposal' without required_fields returns structured missing_fields
    rm_fail = client.post(f"/crm/api/v3/deals/{deal_id}/move", headers=_h(csrf), json={"stage": "proposal"})
    assert rm_fail.status_code == 422
    fail_body = rm_fail.get_json()
    assert fail_body["code"] == "missing_required_fields"
    assert set(fail_body["missing_fields"]) >= {"organization_id", "estimated_budget"}
    assert fail_body["requires_next_action"] is True

    # Supply missing required fields + next_action -> succeeds
    rm_ok = client.post(f"/crm/api/v3/deals/{deal_id}/move", headers=_h(csrf), json={
        "stage": "proposal",
        "organization_id": org_id,
        "estimated_budget": 3000,
        "next_action": "Review proposal with founder",
    })
    assert rm_ok.status_code == 200
    assert rm_ok.get_json()["deal"]["stage"] == "proposal"

    # Moving to lost requires lost_reason
    r_lost_fail = client.post(f"/crm/api/v3/deals/{deal_id}/move", headers=_h(csrf), json={"stage": "lost"})
    assert r_lost_fail.status_code == 422
    assert "lost_reason" in r_lost_fail.get_json()["missing_fields"]

    # Log a call & verify 3-column record view + Client Health
    r_call = client.post(f"/crm/api/v3/records/deal/{deal_id}/log-call", headers=_h(csrf), json={
        "summary": "Budget alignment call",
        "notes": "Confirmed 4 videos/month scope",
        "next_action": "Send final proposal",
    })
    assert r_call.status_code == 201

    r_rec = client.get(f"/crm/api/v3/records/organization/{org_id}")
    assert r_rec.status_code == 200
    rec_json = r_rec.get_json()
    assert rec_json["client_health"]["open_deals"] >= 1
    assert rec_json["client_health"]["days_to_pay"] is None  # BD lacks accounting.view
    assert any(ev["kind"] == "call" for ev in rec_json["activity_stream"])

    # Person linked to a deal with org_id=None must not fail with psycopg IndeterminateDatatype
    r_p = client.post("/crm/api/people", headers=_h(csrf), json={"full_name": "Solo Contact", "email": "solo@p5creator.example"})
    assert r_p.status_code == 201
    solo_pid = r_p.get_json()["person"]["id"]
    client.post("/crm/api/leads", headers=_h(csrf), json={
        "lead_name": "Solo Deal",
        "contact_email": "solo@p5creator.example",
        "primary_person_id": solo_pid,
    })
    with app.app_context():
        from app.db import db_cursor as _dbc

        with _dbc(commit=True) as _c:
            _c.execute("UPDATE leads SET primary_person_id = %s, organization_id = NULL WHERE contact_email = 'solo@p5creator.example'", (solo_pid,))
    r_prec = client.get(f"/crm/api/v3/records/person/{solo_pid}")
    assert r_prec.status_code == 200 and len(r_prec.get_json()["related"]["deals"]) >= 1

    # CSV import dedupe preview
    r_prev = client.post("/crm/api/v3/contacts/import-preview", headers=_h(csrf), json={
        "csv_text": "lead_name,contact_email,brand_name\nP5 Deal Lead,p5deal@p5creator.example,P5 Creator Studio\nFresh Lead,freshp5@newdomain.example,Fresh Studio\n,bad-email,NoName\n"
    })
    assert r_prev.status_code == 200
    pj = r_prev.get_json()
    assert pj["duplicate_count"] == 1 and pj["new_count"] == 1 and pj["invalid_count"] == 1

    # CSV export gated by crm.export
    r_exp = client.get("/crm/export.csv?kind=leads")
    assert r_exp.status_code == 200
    assert "P5 Deal Lead" in r_exp.get_data(as_text=True)

    # Editor lacks crm.export
    login_as(client, *EDITOR)
    assert client.get("/crm/export.csv?kind=leads").status_code == 403


def test_chain_a_signed_proposal_end_to_end(app, client, monkeypatch):
    monkeypatch.setenv("CRM_UI", "v3")
    from app.db import db_cursor, query_all, query_one
    from app.settings_engine import save_module_settings

    csrf = login_as(client, *OWNER)
    with app.app_context():
        save_module_settings("onboarding", {"start_on": "signature"}, _uid(OWNER[0]))

    r_org = client.post("/crm/api/organizations", headers=_h(csrf), json={"name": "ChainA Media", "kind": "creator"})
    org_id = r_org.get_json()["organization"]["id"]
    r_lead = client.post("/crm/api/leads", headers=_h(csrf), json={
        "lead_name": "ChainA Creator",
        "brand_name": "ChainA Media",
        "contact_email": "chaina@chaina.example",
        "estimated_budget": 2400,
    })
    lead_id = r_lead.get_json()["lead"]["id"]
    with app.app_context():
        with db_cursor(commit=True) as cur:
            cur.execute("UPDATE leads SET organization_id = %s WHERE id = %s", (org_id, lead_id))
            cur.execute(
                """
                INSERT INTO proposals (lead_id, title, currency, subtotal, total_amount, billing_type, monthly_deliverables, included_revisions, extra_revision_fee, sla_turnaround_hours, deposit_percent, status)
                VALUES (%s, 'ChainA Monthly Retainer', 'USD', 2400, 2400, 'retainer', 3, 2, 150, 48, 50, 'sent')
                RETURNING id
                """,
                (lead_id,),
            )
            prop_id = int(cur.fetchone()["id"])

    # Sign proposal -> fires proposal.signed -> Chain A runs
    r_sign = client.post(f"/crm/api/v3/proposals/{prop_id}/sign", headers=_h(csrf), json={})
    assert r_sign.status_code == 200
    assert r_sign.get_json()["automation_runs"]

    with app.app_context():
        org = query_one("SELECT lifecycle, legacy_client_id FROM organizations WHERE id = %s", (org_id,))
        assert org["lifecycle"] == "active_client" and org["legacy_client_id"] is not None
        client_id = int(org["legacy_client_id"])

        ctr = query_one("SELECT id, status FROM contracts WHERE client_id = %s ORDER BY id DESC LIMIT 1", (client_id,))
        assert ctr is not None and ctr["status"] == "paused"

        proj = query_one("SELECT id, pm_id FROM projects WHERE client_id = %s ORDER BY id DESC LIMIT 1", (client_id,))
        assert proj is not None and proj["pm_id"] is not None

        delivs = query_all("SELECT id, status, due_at FROM deliverables WHERE project_id = %s ORDER BY id", (proj["id"],))
        assert len(delivs) >= 3
        for d in delivs:
            assert d["status"] == "awaiting_assets"
            # Due dates must never land on Friday (weekday 4)
            assert d["due_at"].astimezone(timezone(timedelta(hours=6))).weekday() != 4

        inv = query_one("SELECT id, status, total_amount FROM invoices WHERE project_id = %s ORDER BY id DESC LIMIT 1", (proj["id"],))
        assert inv is not None and inv["status"] == "draft" and Decimal(str(inv["total_amount"])) == Decimal("1200.00")

        chk = query_all("SELECT step_key FROM client_onboarding_checklists WHERE client_id = %s", (client_id,))
        assert len(chk) >= 5

        ai_job = query_one("SELECT id, job_type, status FROM ai_jobs WHERE entity_kind = 'lead' AND entity_id = %s AND job_type = 'outreach_draft' ORDER BY id DESC LIMIT 1", (lead_id,))
        assert ai_job is not None and ai_job["status"] == "awaiting_review"
        assert query_one("SELECT COUNT(*) AS c FROM email_deliveries WHERE lead_id = %s", (lead_id,))["c"] == 0

        # Automation run steps logged step-by-step
        steps = query_all("SELECT action_type, status FROM automation_run_steps WHERE run_id = %s ORDER BY step_no", (r_sign.get_json()["automation_runs"][0],))
        assert [s["action_type"] for s in steps] == ["project.create_from_template", "email.draft"]
        assert all(s["status"] == "succeeded" for s in steps)

    # Restore default setting
    with app.app_context():
        save_module_settings("onboarding", {"start_on": "deposit"}, _uid(OWNER[0]))


def test_chain_b_assignment_and_once_per_window_nudges(app, monkeypatch):
    monkeypatch.setenv("CRM_UI", "v3")
    from app.db import db_cursor, query_one
    from app.playbooks_v3 import run_chain_b_nudges, suggest_or_assign_assignee
    from app.settings_engine import save_module_settings

    with app.app_context():
        ed_uid = _uid(EDITOR[0])
        pm_uid = _uid(PM[0])
        with db_cursor(commit=True) as cur:
            cur.execute("SELECT id FROM employees WHERE user_id = %s", (ed_uid,))
            emp_id = int(cur.fetchone()["id"])
            cur.execute("UPDATE employees SET skill_tags = ARRAY['long_form']::text[] WHERE id = %s", (emp_id,))
            # The suggester skips people on approved leave today: keep another suite's leave out of this test.
            from app.utils import today_dhaka

            cur.execute("DELETE FROM leave_requests WHERE employee_id = %s AND leave_date = %s AND status = 'approved'", (emp_id, today_dhaka()))
            cur.execute("INSERT INTO clients (company_name, billing_currency) VALUES ('ChainB Client', 'USD') RETURNING id")
            cid = int(cur.fetchone()["id"])
            cur.execute("INSERT INTO projects (client_id, title, pm_id, status) VALUES (%s, 'ChainB Project', %s, 'active') RETURNING id", (cid, pm_uid))
            pid = int(cur.fetchone()["id"])
            # Deliverable in_progress with last update 20 hours ago (spans >= 8h & >= 16h working hours)
            stale_ts = datetime.now(timezone.utc) - timedelta(days=3)
            cur.execute(
                """
                INSERT INTO deliverables (project_id, client_id, title, work_type_key, assigned_editor_id, stage, status, due_at, created_at, updated_at)
                VALUES (%s, %s, 'ChainB Stale Cut', 'long_form', %s, 'rough_cut', 'in_progress', NOW() + INTERVAL '2 days', %s, %s)
                """ ,
                (pid, cid, emp_id, stale_ts, stale_ts),
            )
            # Deliverable delivered 60h ago -> feedback overdue 48h draft
            deliv_ts = datetime.now(timezone.utc) - timedelta(hours=60)
            cur.execute(
                """
                INSERT INTO deliverables (project_id, client_id, title, work_type_key, assigned_editor_id, stage, status, sla_paused_at, due_at, created_at, updated_at)
                VALUES (%s, %s, 'ChainB Delivered Cut', 'long_form', %s, 'client_review', 'delivered', %s, NOW() + INTERVAL '2 days', %s, %s)
                RETURNING id
                """,
                (pid, cid, emp_id, deliv_ts, deliv_ts, deliv_ts),
            )
            fb_did = int(cur.fetchone()["id"])
            # Unassigned deliverable for suggest/auto-assign test
            cur.execute(
                """
                INSERT INTO deliverables (project_id, client_id, title, work_type_key, stage, status, due_at)
                VALUES (%s, %s, 'ChainB Unassigned', 'long_form', 'footage_received', 'to_do', NOW() + INTERVAL '2 days')
                RETURNING id
                """,
                (pid, cid),
            )
            un_did = int(cur.fetchone()["id"])

        save_module_settings("production", {"auto_assign": False}, _uid(OWNER[0]))
        s_res = suggest_or_assign_assignee(un_did)
        assert s_res["assigned"] is False and s_res["suggested"]["employee_id"] == emp_id

        first = run_chain_b_nudges()
        assert first["stale_nudges"] >= 2
        assert first["feedback_drafts"] >= 1
        assert query_one("SELECT id FROM ai_jobs WHERE entity_kind = 'deliverable' AND entity_id = %s AND job_type = 'followup_draft'", (fb_did,)) is not None

        # Second run in the same window fires ZERO duplicate nudges
        second = run_chain_b_nudges()
        assert second["stale_nudges"] == 0 and second["feedback_drafts"] == 0


def test_chain_c_invoice_line_dunning_and_payroll_v2_draft(app, client, monkeypatch):
    monkeypatch.setenv("CRM_UI", "v3")
    monkeypatch.setenv("PAYROLL_ENGINE", "v2")
    monkeypatch.setenv("GAMIFICATION_ENGINE", "on")

    from app.db import db_cursor, query_one
    from app.playbooks_v3 import draft_deliverable_invoice_line, run_chain_c_dunning

    csrf_owner = login_as(client, *OWNER)
    with app.app_context():
        with db_cursor(commit=True) as cur:
            cur.execute("INSERT INTO clients (company_name, billing_currency) VALUES ('ChainC Client', 'USD') RETURNING id")
            cid = int(cur.fetchone()["id"])
            cur.execute("INSERT INTO contracts (client_id, contract_code, title, current_version, status) VALUES (%s, 'CTR-CHC-1', 'ChainC Package', 1, 'active') RETURNING id", (cid,))
            ctrid = int(cur.fetchone()["id"])
            cur.execute(
                "INSERT INTO contract_versions (contract_id, version_number, billing_type, monthly_fee, currency, monthly_deliverables, included_revisions, extra_revision_fee) VALUES (%s, 1, 'package', 1000, 'USD', 2, 1, 150)",
                (ctrid,),
            )
            cur.execute("INSERT INTO projects (client_id, contract_id, title, budget_amount, currency, status) VALUES (%s, %s, 'ChainC Project', 1000, 'USD', 'active') RETURNING id", (cid, ctrid))
            pid = int(cur.fetchone()["id"])
            cur.execute(
                """
                INSERT INTO deliverables (project_id, client_id, title, stage, status, extra_revision_approved, extra_revision_fee_applied, due_at)
                VALUES (%s, %s, 'ChainC Completed Video', 'final_delivery', 'completed', TRUE, 150.00, NOW() + INTERVAL '1 day')
                RETURNING id
                """,
                (pid, cid),
            )
            did = int(cur.fetchone()["id"])
            # Overdue sent invoice (4 days past due) for dunning (requires posted journal_entry_id)
            cur.execute(
                "INSERT INTO journal_entries (entry_number, entry_date, reference_type, description, status) VALUES ('JE-DUN-001', CURRENT_DATE - 14, 'invoice', 'ChainC Dunning Test', 'posted') RETURNING id"
            )
            je_dun_id = int(cur.fetchone()["id"])
            cur.execute(
                """
                INSERT INTO invoices (invoice_number, client_id, contract_id, milestone_type, currency, subtotal, total_amount, fx_rate_to_bdt, total_bdt_invoice_date, issue_date, due_date, status, journal_entry_id)
                VALUES ('INV-DUN-001', %s, %s, 'one_off', 'USD', 500, 500, 120, 60000, CURRENT_DATE - 14, CURRENT_DATE - 4, 'sent', %s)
                """,
                (cid, ctrid, je_dun_id),
            )
            cur.execute("INSERT INTO organizations (name, legacy_client_id, lifecycle) VALUES ('ChainC Org', %s, 'active_client')", (cid,))

        res_line = draft_deliverable_invoice_line(did)
        assert res_line["lines_added"] == 2
        inv_draft = query_one("SELECT total_amount FROM invoices WHERE id = %s", (res_line["invoice_id"],))
        assert Decimal(str(inv_draft["total_amount"])) == Decimal("650.00")

        # Idempotent replay adds 0 lines
        assert draft_deliverable_invoice_line(did)["lines_added"] == 0

        dun = run_chain_c_dunning()
        assert dun["drafts_created"] >= 1
        assert run_chain_c_dunning()["drafts_created"] == 0
        assert query_one("SELECT id FROM ai_jobs WHERE job_type = 'followup_draft' AND output_json ->> 'subject' LIKE %s", ("%INV-DUN-001%",)) is not None

        # Ensure an active pay_profile exists so payroll v2 draft builds cleanly
        ed_uid = _uid(EDITOR[0])
        with db_cursor(commit=True) as cur:
            cur.execute("SELECT id FROM employees WHERE user_id = %s", (ed_uid,))
            emp_id = int(cur.fetchone()["id"])
            cur.execute("SELECT 1 FROM pay_profiles WHERE employee_id = %s AND status = 'active'", (emp_id,))
            if not cur.fetchone():
                cur.execute(
                    "INSERT INTO pay_profiles (employee_id, pay_type, base_amount, currency, effective_from, status) VALUES (%s, 'fixed', 30000, 'BDT', '2026-01-01', 'active')",
                    (emp_id,),
                )

    # Close attendance month -> triggers month.attendance_closed -> payroll.prepare_run
    from app.utils import today_dhaka

    target_month = today_dhaka().strftime("%Y-%m")
    r_close = client.post("/payroll/api/v3/attendance-close", headers=_h(csrf_owner), json={"month_key": target_month})
    assert r_close.status_code == 200
    assert r_close.get_json()["automation_runs"]
    with app.app_context():
        pr = query_one("SELECT id, status, origin, verified_by FROM payroll_runs WHERE month_key = %s AND status = 'draft' ORDER BY id DESC LIMIT 1", (target_month,))
        assert pr is not None and pr["origin"] == "autodraft" and pr["verified_by"] is None


def test_chain_d_youtube_prospecting_caps_unsub_reply_and_ceo_report(app, client, monkeypatch):
    monkeypatch.setenv("CRM_UI", "v3")
    from app.crm_journey import suppress_email
    from app.db import db_cursor, query_one
    from app.outreach_engine import process_inbound_message

    csrf = login_as(client, *OWNER)

    # Create a sequence
    r_seq = client.post("/outreach/api/v3/sequences", headers=_h(csrf), json={
        "name": "P5 YouTube Creator Seq",
        "steps": [{"step_order": 1, "delay_days": 0, "subject": "Edit idea", "body_text": "Hi {{lead_name}}"}],
    })
    assert r_seq.status_code == 201
    seq_id = r_seq.get_json()["sequence"]["id"]

    # Save a YouTube search
    r_yt = client.post("/outreach/api/v3/youtube-searches", headers=_h(csrf), json={
        "name": "Tech Channels 50k+",
        "query": "tech review",
        "min_subscribers": 50000,
        "top_n": 5,
    })
    assert r_yt.status_code == 201
    search_id = r_yt.get_json()["search"]["id"]

    # Refresh with fixture candidates (0 external HTTP!)
    r_ref = client.post(f"/outreach/api/v3/youtube-searches/{search_id}/refresh", headers=_h(csrf), json={
        "candidates": [
            {"name": "Eligible Creator", "email": "eligible@ytcreator.example", "channel_url": "https://youtube.com/@eligibleyt", "subscriber_count": 120000},
            {"name": "Suppressed Creator", "email": "suppressed@ytcreator.example", "channel_url": "https://youtube.com/@suppressedyt", "subscriber_count": 150000},
            {"name": "Too Small", "email": "small@ytcreator.example", "channel_url": "https://youtube.com/@smallyt", "subscriber_count": 500},
        ]
    })
    assert r_ref.status_code == 200 and r_ref.get_json()["added"] == 2

    with app.app_context():
        with db_cursor(commit=True) as cur:
            suppress_email(cur, "suppressed@ytcreator.example", reason="unsubscribed")

    q_items = client.get("/outreach/api/v3/prospect-queue").get_json()["items"]
    elig = next(it for it in q_items if it["email"] == "eligible@ytcreator.example")
    supp = next(it for it in q_items if it["email"] == "suppressed@ytcreator.example")

    # Approve eligible -> creates lead & enrolls
    d_ok = client.post(f"/outreach/api/v3/prospect-queue/{elig['id']}/decide", headers=_h(csrf), json={"decision": "approve", "sequence_id": seq_id})
    assert d_ok.status_code == 200 and d_ok.get_json()["enrolled"] is True
    elig_lead_id = d_ok.get_json()["lead_id"]

    # Approve suppressed -> creates lead, REFUSES sequence enrolment
    d_sup = client.post(f"/outreach/api/v3/prospect-queue/{supp['id']}/decide", headers=_h(csrf), json={"decision": "approve", "sequence_id": seq_id})
    assert d_sup.status_code == 200
    assert d_sup.get_json()["enrolled"] is False
    assert d_sup.get_json()["skipped_enrol_reason"] == "unsubscribed_or_suppressed"

    # Interested reply moves deal to discovery and queues booking reply draft
    with app.app_context():
        with db_cursor(commit=True) as cur:
            cur.execute(
                """
                INSERT INTO outreach_mailboxes (email_address, display_name, provider, sending_domain, is_enabled)
                VALUES ('bd@storyzenic.example', 'BD', 'resend', 'storyzenic.example', FALSE)
                ON CONFLICT (email_address) DO UPDATE SET display_name = 'BD'
                RETURNING id
                """
            )
            mb_id = int(cur.fetchone()["id"])
        res_in = process_inbound_message(
            mb_id,
            provider_thread_id="th-p5-interested",
            rfc_message_id="<p5-int@ytcreator.example>",
            subject="Re: Edit idea",
            from_email="eligible@ytcreator.example",
            body_text="Yes! Sounds great, let's chat this week.",
        )
        # Human categorizes as interested -> fires outreach.reply_received -> Chain D
        client.post(f"/outreach/api/threads/{res_in['thread']['id']}/categorize", headers=_h(csrf), json={"category": "interested"})
        ld = query_one("SELECT stage FROM leads WHERE id = %s", (elig_lead_id,))
        assert ld["stage"] == "discovery"
        draft_job = query_one("SELECT id, status FROM ai_jobs WHERE entity_kind = 'lead' AND entity_id = %s AND job_type = 'outreach_draft' ORDER BY id DESC LIMIT 1", (elig_lead_id,))
        assert draft_job is not None and draft_job["status"] == "awaiting_review"

    # Weekly CEO Report
    r_ceo = client.post("/overview/api/v3/ceo-report", headers=_h(csrf), json={})
    assert r_ceo.status_code == 200, r_ceo.get_json()
    rep = r_ceo.get_json()["report"]
    assert {"week_key", "pipeline_movement", "meetings", "outreach_stats", "production", "finance", "points_top3"} <= set(rep)


def test_ai_readonly_qa_and_overview_money_visibility(app, client, monkeypatch):
    monkeypatch.setenv("CRM_UI", "v3")
    monkeypatch.setenv("GAMIFICATION_ENGINE", "shadow")

    # Owner sees money tiles + overdue invoices in Q&A
    csrf_ow = login_as(client, *OWNER)
    r_ov_ow = client.get("/overview/api/v3/summary")
    assert r_ov_ow.status_code == 200
    ov_ow = r_ov_ow.get_json()
    assert ov_ow["show_money_tiles"] is True
    assert any(t["group"] == "money" for t in ov_ow["tiles"])

    r_qa_ow = client.post("/ai/api/v3/qa", headers=_h(csrf_ow), json={"question": "Which clients are late on payment and who is closest to Tier 4?"})
    assert r_qa_ow.status_code == 200
    qa_ow = r_qa_ow.get_json()
    assert qa_ow["read_only"] is True and "invoices" in qa_ow["sources"] and "point_awards" in qa_ow["sources"]

    # PM lacks accounting.view -> money tiles completely hidden on Overview
    login_as(client, *PM)
    r_ov_pm = client.get("/overview/api/v3/summary")
    assert r_ov_pm.status_code == 200
    ov_pm = r_ov_pm.get_json()
    assert ov_pm["show_money_tiles"] is False
    assert ov_pm["money"] is None
    assert not any(t["group"] == "money" for t in ov_pm["tiles"])

    # BD lacks overview.view (403 on Overview) and accounting.view (Q&A refuses overdue invoice data)
    csrf_bd = login_as(client, *BD)
    r_ov_bd = client.get("/overview/api/v3/summary")
    assert r_ov_bd.status_code == 403

    r_qa_bd = client.post("/ai/api/v3/qa", headers=_h(csrf_bd), json={"question": "Which clients are late on payment?"})
    assert r_qa_bd.status_code == 200
    assert r_qa_bd.get_json()["data"].get("accounting_restricted") is True
