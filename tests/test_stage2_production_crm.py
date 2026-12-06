"""Stage 2 Exit Gate Tests: CRM Lead -> Proposal -> Contract + Invoice, 7-stage Production, Revision Overage Flag, 80%/100% SLA."""
from __future__ import annotations

from datetime import timedelta

from app.db import db_cursor, query_one
from app.utils import utc_now
from tests.conftest import login_as
from worker import run_sla_check


def test_crm_lead_to_proposal_to_contract_and_invoice(app, client):
    csrf_bd = login_as(client, "bd@storyzenic.com", "BD!2026")

    # 1. Create Lead
    r_lead = client.post(
        "/crm/api/leads",
        headers={"X-CSRF-Token": csrf_bd},
        json={
            "lead_name": "Jordan Blake",
            "brand_name": "Velocity Creator Lab",
            "contact_email": "jordan@velocity.example",
            "creator_channel_url": "https://youtube.com/@velocitylab",
            "source": "Outbound",
            "service_interest": "YouTube Long-Form Retainer",
            "estimated_budget": 3000,
            "currency": "USD",
        },
    )
    assert r_lead.status_code == 201
    lead_id = r_lead.get_json()["lead"]["id"]

    # 2. Build Proposal (2 included revisions, 48h SLA, 50% deposit)
    r_prop = client.post(
        "/crm/api/proposals",
        headers={"X-CSRF-Token": csrf_bd},
        json={
            "lead_id": lead_id,
            "title": "Velocity Monthly Retainer",
            "total_amount": 3000,
            "currency": "USD",
            "billing_type": "retainer",
            "monthly_deliverables": 4,
            "included_revisions": 2,
            "extra_revision_fee": 150,
            "sla_turnaround_hours": 48,
            "deposit_percent": 50,
        },
    )
    assert r_prop.status_code == 201
    prop_id = r_prop.get_json()["proposal"]["id"]

    # 3. 1-click convert -> Client + Contract v1 + Project + Deposit Invoice + Pending BD Commission
    # BD may only convert a client-accepted proposal (D-02); simulate the client's e-sign acceptance.
    with app.app_context():
        with db_cursor(commit=True) as cur:
            cur.execute("UPDATE proposals SET status = 'accepted' WHERE id = %s", (prop_id,))
    r_conv = client.post(
        f"/crm/api/proposals/{prop_id}/convert",
        headers={"X-CSRF-Token": csrf_bd},
        json={},
    )
    assert r_conv.status_code == 201
    conv = r_conv.get_json()
    assert conv["client_id"] > 0
    assert conv["contract_id"] > 0
    assert conv["project_id"] > 0
    assert conv["invoice_id"] > 0

    # BD conversion leaves a DRAFT deposit invoice without a journal; accounts issues it (posts AR/Revenue).
    with app.app_context():
        inv_draft = query_one("SELECT status, journal_entry_id FROM invoices WHERE id = %s", (conv["invoice_id"],))
        assert inv_draft["status"] == "draft" and inv_draft["journal_entry_id"] is None
    csrf_acc = login_as(client, "accounts@storyzenic.com", "Accounts!2026")
    r_issue = client.post(f"/accounting/api/invoices/{conv['invoice_id']}/issue", headers={"X-CSRF-Token": csrf_acc}, json={})
    assert r_issue.status_code == 200

    with app.app_context():
        inv = query_one("SELECT * FROM invoices WHERE id = %s", (conv["invoice_id"],))
        assert float(inv["total_amount"]) == 1500.00
        assert inv["currency"] == "USD"
        assert inv["journal_entry_id"] is not None

        # Verify balanced AR/Revenue journal entry
        je_sum = query_one(
            "SELECT SUM(debit_bdt) AS dr, SUM(credit_bdt) AS cr FROM journal_lines WHERE journal_entry_id = %s",
            (inv["journal_entry_id"],),
        )
        assert je_sum["dr"] == je_sum["cr"] and je_sum["dr"] > 0


def test_production_seven_stages_and_revision_overage_guard(app, client):
    csrf_pm = login_as(client, "pm@storyzenic.com", "PM!2026")
    with app.app_context():
        proj = query_one("SELECT id FROM projects ORDER BY id DESC LIMIT 1")
        ed = query_one("SELECT id FROM employees WHERE work_email = 'editor@storyzenic.com'")

    # Create deliverable with 2 included revisions
    r_del = client.post(
        "/production/api/deliverables",
        headers={"X-CSRF-Token": csrf_pm},
        json={
            "project_id": proj["id"],
            "title": "Test Docu Edit #99",
            "assigned_editor_id": ed["id"],
            "included_revisions": 2,
            "sla_hours": 48,
            "raw_footage_url": "https://drive.google.com/drive/folders/raw99",
        },
    )
    assert r_del.status_code == 201
    did = r_del.get_json()["deliverable"]["id"]

    # Links-only check: reject invalid URL
    r_bad_link = client.post(
        f"/production/api/deliverables/{did}/links",
        headers={"X-CSRF-Token": csrf_pm},
        json={"url": "ftp://bad-host/video.mp4", "link_kind": "review_v"},
    )
    assert r_bad_link.status_code == 400

    # Editor runs stages: footage_received -> rough_cut -> sound_color -> internal_qc -> client_review
    csrf_ed = login_as(client, "editor@storyzenic.com", "Editor!2026")
    for st in ("rough_cut", "sound_color", "internal_qc", "client_review"):
        res = client.post(
            f"/production/api/deliverables/{did}/transition",
            headers={"X-CSRF-Token": csrf_ed},
            json={"to_stage": st},
        )
        assert res.status_code == 200

    # Round 1 & Round 2 revisions within allowance (no overage). Client revision rounds are recorded by PM/owner,
    # not by editors (D-39); the editor sends the cut back to client review.
    for round_no in (1, 2):
        csrf_pm = login_as(client, "pm@storyzenic.com", "PM!2026")
        r_rev = client.post(
            f"/production/api/deliverables/{did}/transition",
            headers={"X-CSRF-Token": csrf_pm},
            json={"to_stage": "revisions", "note": f"Client notes round {round_no}"},
        )
        assert r_rev.status_code == 200
        assert r_rev.get_json()["overage_triggered"] is False
        csrf_ed = login_as(client, "editor@storyzenic.com", "Editor!2026")
        r_back = client.post(
            f"/production/api/deliverables/{did}/transition",
            headers={"X-CSRF-Token": csrf_ed},
            json={"to_stage": "client_review"},
        )
        assert r_back.status_code == 200

    # Round N+1 (Round 3 > 2): overage flag MUST fire and block moving forward without approval
    csrf_pm = login_as(client, "pm@storyzenic.com", "PM!2026")
    r_over = client.post(
        f"/production/api/deliverables/{did}/transition",
        headers={"X-CSRF-Token": csrf_pm},
        json={"to_stage": "revisions", "note": "Extra round 3"},
    )
    assert r_over.status_code == 200
    assert r_over.get_json()["overage_triggered"] is True

    # Editor blocked from advancing out of revisions while unapproved
    csrf_ed = login_as(client, "editor@storyzenic.com", "Editor!2026")
    r_blocked = client.post(
        f"/production/api/deliverables/{did}/transition",
        headers={"X-CSRF-Token": csrf_ed},
        json={"to_stage": "final_delivery"},
    )
    assert r_blocked.status_code == 409

    # The PM who triggered the overage cannot approve it (dual control, D-16); the owner can.
    csrf_pm = login_as(client, "pm@storyzenic.com", "PM!2026")
    r_self = client.post(
        f"/production/api/deliverables/{did}/approve-overage",
        headers={"X-CSRF-Token": csrf_pm},
        json={"bill_client": True},
    )
    assert r_self.status_code == 403
    csrf_own = login_as(client, "owner@storyzenic.com", "StoryZenic!2026")
    r_appr = client.post(
        f"/production/api/deliverables/{did}/approve-overage",
        headers={"X-CSRF-Token": csrf_own},
        json={"bill_client": True},
    )
    assert r_appr.status_code == 200

    csrf_ed = login_as(client, "editor@storyzenic.com", "Editor!2026")
    r_no_client = client.post(f"/production/api/deliverables/{did}/transition", headers={"X-CSRF-Token": csrf_ed}, json={"to_stage": "final_delivery"})
    assert r_no_client.status_code == 409  # R-D-16: overage approval is not client sign-off
    with app.app_context():
        with db_cursor(commit=True) as cur:
            cur.execute("UPDATE deliverables SET client_approved_at = NOW() WHERE id = %s", (did,))
    r_final = client.post(
        f"/production/api/deliverables/{did}/transition",
        headers={"X-CSRF-Token": csrf_ed},
        json={"to_stage": "final_delivery", "link_url": "https://frame.io/presentations/final-99"},
    )
    assert r_final.status_code == 200
    assert r_final.get_json()["deliverable"]["stage"] == "final_delivery"


def test_sla_80_and_100_percent_alerts(app, client):
    with app.app_context():
        proj = query_one("SELECT id, client_id FROM projects ORDER BY id LIMIT 1")
        now = utc_now()
        with db_cursor(commit=True) as cur:
            # 85% elapsed -> should trigger at_risk
            cur.execute(
                """
                INSERT INTO deliverables (project_id, client_id, title, stage, sla_hours, footage_received_at, due_at, sla_status)
                VALUES (%s, %s, %s, 'rough_cut', 100, %s, %s, 'on_track')
                RETURNING id
                """,
                (proj["id"], proj["client_id"], "SLA 85% Test", now - timedelta(hours=85), now + timedelta(hours=15)),
            )
            d85 = cur.fetchone()["id"]
            # 105% elapsed -> should trigger overdue
            cur.execute(
                """
                INSERT INTO deliverables (project_id, client_id, title, stage, sla_hours, footage_received_at, due_at, sla_status)
                VALUES (%s, %s, %s, 'rough_cut', 100, %s, %s, 'on_track')
                RETURNING id
                """,
                (proj["id"], proj["client_id"], "SLA 105% Test", now - timedelta(hours=105), now - timedelta(hours=5)),
            )
            d105 = cur.fetchone()["id"]

        res = run_sla_check()
        assert res["at_risk"] >= 1
        assert res["overdue"] >= 1

        row85 = query_one("SELECT sla_status FROM deliverables WHERE id = %s", (d85,))
        row105 = query_one("SELECT sla_status FROM deliverables WHERE id = %s", (d105,))
        assert row85["sla_status"] == "at_risk"
        assert row105["sla_status"] == "overdue"
