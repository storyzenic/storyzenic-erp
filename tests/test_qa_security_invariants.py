"""Comprehensive QA/QC Invariant, Security & Edge-Case Test Suite."""
from __future__ import annotations

from datetime import date
import hashlib
import hmac
import io
import json

from app.db import db_cursor, query_one
from sync_agent import agent as sync_agent_mod
from tests.conftest import login_as
from worker import run_monthly_retainer_drafts, run_subscription_alerts


def test_dual_control_invoice_void_reverses_journal_and_keeps_tb_zero(app, client):
    csrf_acc = login_as(client, "accounts@storyzenic.com", "Accounts!2026")
    with app.app_context():
        cl = query_one("SELECT id FROM clients ORDER BY id LIMIT 1")

    r_inv = client.post(
        "/accounting/api/invoices",
        headers={"X-CSRF-Token": csrf_acc},
        json={"client_id": cl["id"], "currency": "USD", "total_amount": 400, "fx_rate_to_bdt": 120.0, "description": "Void Drill"},
    )
    assert r_inv.status_code == 201
    inv_id = r_inv.get_json()["invoice"]["id"]

    # Accounts requests void
    r_req = client.post(
        f"/accounting/api/invoices/{inv_id}/void-request",
        headers={"X-CSRF-Token": csrf_acc},
        json={"reason": "Duplicate billing test"},
    )
    assert r_req.status_code == 201
    approval_id = r_req.get_json()["approval_id"]

    # Self-approval rejected (403)
    r_self = client.post(
        f"/admin/api/approvals/{approval_id}/decide",
        headers={"X-CSRF-Token": csrf_acc},
        json={"decision": "approved"},
    )
    assert r_self.status_code == 403

    # Owner approves void -> reversing journal posted, invoice preserved as voided
    csrf_owner = login_as(client, "owner@storyzenic.com", "StoryZenic!2026")
    r_ok = client.post(
        f"/admin/api/approvals/{approval_id}/decide",
        headers={"X-CSRF-Token": csrf_owner},
        json={"decision": "approved", "decision_note": "Confirmed duplicate"},
    )
    assert r_ok.status_code == 200

    with app.app_context():
        inv = query_one("SELECT status, void_reason FROM invoices WHERE id = %s", (inv_id,))
        assert inv["status"] == "voided"
        assert inv["void_reason"] == "Duplicate billing test"
        rev_je = query_one("SELECT id FROM journal_entries WHERE reference_type = 'invoice_void' AND reference_id = %s", (inv_id,))
        assert rev_je is not None

    tb = client.get("/accounting/api/trial-balance").get_json()
    assert tb["difference"] == "0.00"


def test_dual_control_retainer_credit_adjustment(app, client):
    csrf_pm = login_as(client, "pm@storyzenic.com", "PM!2026")
    with app.app_context():
        cv = query_one("SELECT id, retainer_credits_remaining FROM contract_versions ORDER BY id LIMIT 1")
        before = cv["retainer_credits_remaining"]

    r_adj = client.post(
        f"/clients/api/contract-versions/{cv['id']}/retainer-adjust",
        headers={"X-CSRF-Token": csrf_pm},
        json={"delta_credits": 2, "reason": "Goodwill rollover credits"},
    )
    assert r_adj.status_code == 201
    aid = r_adj.get_json()["approval_id"]

    csrf_owner = login_as(client, "owner@storyzenic.com", "StoryZenic!2026")
    r_dec = client.post(
        f"/admin/api/approvals/{aid}/decide",
        headers={"X-CSRF-Token": csrf_owner},
        json={"decision": "approved"},
    )
    assert r_dec.status_code == 200
    with app.app_context():
        after = query_one("SELECT retainer_credits_remaining FROM contract_versions WHERE id = %s", (cv["id"],))["retainer_credits_remaining"]
        assert after == before + 2


def test_links_only_policy_blocks_video_file_uploads(app, client):
    csrf_ed = login_as(client, "editor@storyzenic.com", "Editor!2026")
    with app.app_context():
        d = query_one("SELECT id FROM deliverables ORDER BY id LIMIT 1")
    resp = client.post(
        f"/production/api/deliverables/{d['id']}/links",
        headers={"X-CSRF-Token": csrf_ed},
        data={"file": (io.BytesIO(b"fake-mp4-bytes"), "cut.mp4"), "link_kind": "review_v"},
        content_type="multipart/form-data",
    )
    assert resp.status_code == 400
    assert "forbidden" in resp.get_json()["error"].lower()


def test_framer_webhook_hmac_and_idempotency(app, client, monkeypatch):
    monkeypatch.setenv("FRAMER_WEBHOOK_SECRET", "test-framer-secret-xyz")
    payload = json.dumps({"submission_id": "frm-qa-001", "name": "Samir Khan", "brand": "TechPulse", "email": "samir@techpulse.example", "budget": 1800}).encode("utf-8")

    # Bad signature -> 401
    r_bad = client.post("/api/v1/webhooks/framer", data=payload, content_type="application/json", headers={"X-Framer-Signature": "sha256=deadbeef"})
    assert r_bad.status_code == 401

    sig = "sha256=" + hmac.new(b"test-framer-secret-xyz", payload, hashlib.sha256).hexdigest()
    r1 = client.post("/api/v1/webhooks/framer", data=payload, content_type="application/json", headers={"X-Framer-Signature": sig})
    assert r1.status_code == 200 and r1.get_json()["created"] is True

    # Replay same submission_id -> deduplicated
    r2 = client.post("/api/v1/webhooks/framer", data=payload, content_type="application/json", headers={"X-Framer-Signature": sig})
    assert r2.status_code == 200 and r2.get_json()["created"] is False


def test_bd_commission_moves_pending_to_earned_on_deposit_settlement(app, client):
    csrf_bd = login_as(client, "bd@storyzenic.com", "BD!2026")
    lead_id = client.post(
        "/crm/api/leads",
        headers={"X-CSRF-Token": csrf_bd},
        json={"lead_name": "Comm Test", "brand_name": "Comm Brand", "estimated_budget": 2000, "currency": "USD"},
    ).get_json()["lead"]["id"]
    prop_id = client.post(
        "/crm/api/proposals",
        headers={"X-CSRF-Token": csrf_bd},
        json={"lead_id": lead_id, "total_amount": 2000, "deposit_percent": 50},
    ).get_json()["proposal"]["id"]
    with app.app_context():
        with db_cursor(commit=True) as cur:
            cur.execute("UPDATE proposals SET status = 'accepted' WHERE id = %s", (prop_id,))
    inv_id = client.post(f"/crm/api/proposals/{prop_id}/convert", headers={"X-CSRF-Token": csrf_bd}, json={}).get_json()["invoice_id"]

    with app.app_context():
        comm = query_one("SELECT status FROM commissions WHERE invoice_id = %s", (inv_id,))
        assert comm["status"] == "pending"

    csrf_acc = login_as(client, "accounts@storyzenic.com", "Accounts!2026")
    assert client.post(f"/accounting/api/invoices/{inv_id}/issue", headers={"X-CSRF-Token": csrf_acc}, json={}).status_code == 200
    r_pay = client.post(
        f"/accounting/api/invoices/{inv_id}/pay",
        headers={"X-CSRF-Token": csrf_acc},
        json={"channel": "Wise", "amount_received_fx": 1000, "actual_bdt_received": 120000, "gateway_fee_bdt": 0},
    )
    assert r_pay.status_code == 201
    with app.app_context():
        comm2 = query_one("SELECT status FROM commissions WHERE invoice_id = %s", (inv_id,))
        assert comm2["status"] == "earned"


def test_subscriptions_worker_retainers_and_static_assets(app, client):
    csrf_acc = login_as(client, "accounts@storyzenic.com", "Accounts!2026")
    with app.app_context():
        sub = query_one("SELECT id FROM subscriptions ORDER BY id LIMIT 1")
    r_sub = client.post(f"/accounting/api/subscriptions/{sub['id']}/pay", headers={"X-CSRF-Token": csrf_acc}, json={})
    if r_sub.status_code == 202:
        # A renewal that, with this user's other spend, crosses the rolling cap waits for a second person.
        csrf_own = login_as(client, "owner@storyzenic.com", "StoryZenic!2026")
        assert client.post(
            f"/admin/api/approvals/{r_sub.get_json()['approval_id']}/decide",
            headers={"X-CSRF-Token": csrf_own},
            json={"decision": "approved"},
        ).status_code == 200
    else:
        assert r_sub.status_code == 200

    with app.app_context():
        assert run_subscription_alerts() >= 0
        created_1 = run_monthly_retainer_drafts(date(2027, 1, 1))
        created_2 = run_monthly_retainer_drafts(date(2027, 1, 1))
        assert created_1 >= 1
        assert created_2 == 0  # idempotent!

    assert client.get("/accounting/api/trial-balance").get_json()["difference"] == "0.00"

    # Verify all static CSS, JS, Chart.js, StoryZenic brand SVGs, marks SVGs & SaaS icons serve 200
    for asset in (
        "/static/css/brand.css",
        "/static/js/brand.js",
        "/static/js/chart.umd.min.js",
        "/static/brand/favicon.svg",
        "/static/brand/story-zenic-logo.svg",
        "/static/brand/story-zenic-lockup-dark.svg",
        "/static/brand/story-zenic-lockup-light.svg",
        "/static/img/marks/premiere.svg",
        "/static/img/marks/aftereffects.svg",
        "/static/img/marks/davinci.svg",
        "/static/img/marks/finalcut.svg",
        "/static/img/marks/blender.svg",
        "/static/img/marks/youtube.svg",
        "/static/img/marks/instagram.svg",
        "/static/img/marks/tiktok.svg",
        "/static/img/marks/facebook.svg",
        "/static/img/marks/gemini.svg",
        "/static/img/marks/claude.svg",
        "/static/img/marks/grok.svg",
        "/static/img/marks/chatgpt.svg",
        "/static/img/subs/adobe.com.png",
        "/static/img/subs/frame.io.png",
        "/static/img/subs/capcut.com.png",
        "/static/img/subs/claude.ai.png",
        "/static/img/subs/openai.com.png",
        "/static/img/subs/dropbox.com.png",
        "/static/img/subs/drive.google.com.png",
        "/static/img/subs/hetzner.com.png",
        "/static/img/subs/webwork-tracker.com.png",
    ):
        r = client.get(asset)
        assert r.status_code == 200, f"Static asset {asset} failed: {r.status_code}"


def test_sync_agent_offline_queue_buffers_when_unreachable(tmp_path, monkeypatch):
    qfile = tmp_path / "queue.json"
    monkeypatch.setattr(sync_agent_mod, "QUEUE_FILE", qfile)
    res = sync_agent_mod.run_sync_cycle("http://127.0.0.1:59999", "tok", mock=True)
    assert res["ok"] is False
    assert res["queued"] == 6
    assert qfile.exists() and len(json.loads(qfile.read_text())) == 6
