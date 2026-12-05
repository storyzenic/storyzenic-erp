"""Regression tests for Batch 1 audit fixes (P0-1, P0-6, P0-8, P0-11, P0-12, H8)."""
from __future__ import annotations

import hashlib
import hmac
import json
import time

from app.db import db_cursor, query_one
from app.mcp_server import generate_mcp_token
from tests.conftest import get_csrf_from_html, login_as


def test_production_state_machine_idor_slack_mcp_and_internal_qc(app, client, monkeypatch):
    csrf_pm = login_as(client, "pm@storyzenic.com", "PM!2026")
    with app.app_context():
        proj = query_one("SELECT id FROM projects ORDER BY id LIMIT 1")
        ed1 = query_one("SELECT id, user_id FROM employees WHERE work_email = 'editor@storyzenic.com'")
        bd_user = query_one("SELECT id FROM users WHERE email = 'bd@storyzenic.com'")

    # Create two deliverables: d_assigned (to editor1) and d_other (unassigned)
    r1 = client.post(
        "/production/api/deliverables",
        headers={"X-CSRF-Token": csrf_pm},
        json={"project_id": proj["id"], "title": "Assigned Cut Batch1", "assigned_editor_id": ed1["id"], "included_revisions": 1},
    )
    r2 = client.post(
        "/production/api/deliverables",
        headers={"X-CSRF-Token": csrf_pm},
        json={"project_id": proj["id"], "title": "Unassigned Cut Batch1"},
    )
    assert r1.status_code == 201 and r2.status_code == 201
    d_assigned = r1.get_json()["deliverable"]["id"]
    d_other = r2.get_json()["deliverable"]["id"]

    # Seed an unresolved internal comment on d_other by PM for IDOR test
    r_pm_cmt = client.post(
        f"/production/api/deliverables/{d_other}/review-comments",
        headers={"X-CSRF-Token": csrf_pm},
        json={"timecode": "00:10", "body": "PM secret note"},
    )
    assert r_pm_cmt.status_code == 201
    other_cmt_id = r_pm_cmt.get_json()["comment"]["id"]

    # Switch to editor1: IDOR checks on d_other must return 403
    csrf_ed = login_as(client, "editor@storyzenic.com", "Editor!2026")
    board_html = client.get("/production").get_data(as_text=True)
    assert "Assigned Cut Batch1" in board_html
    assert "Unassigned Cut Batch1" not in board_html

    assert client.post(f"/production/api/deliverables/{d_other}/transition", headers={"X-CSRF-Token": csrf_ed}, json={"to_stage": "rough_cut"}).status_code == 403
    assert client.post(f"/production/api/deliverables/{d_other}/links", headers={"X-CSRF-Token": csrf_ed}, json={"url": "https://frame.io/v1", "link_kind": "review_v"}).status_code == 403
    assert client.post(f"/production/api/deliverables/{d_other}/log-hours", headers={"X-CSRF-Token": csrf_ed}, json={"hours": 2}).status_code == 403
    assert client.get(f"/production/api/deliverables/{d_other}/review-comments").status_code == 403
    assert client.post(f"/production/api/deliverables/{d_other}/review-comments", headers={"X-CSRF-Token": csrf_ed}, json={"body": "idor"}).status_code == 403
    assert client.post(f"/production/api/review-comments/{other_cmt_id}/resolve", headers={"X-CSRF-Token": csrf_ed}, json={"resolved": True}).status_code == 403
    assert client.post(f"/production/api/deliverables/{d_other}/convert-comments-revision", headers={"X-CSRF-Token": csrf_ed}, json={}).status_code == 403

    # Editor cannot jump d_assigned straight to final_delivery (no stage skipping)
    r_skip = client.post(
        f"/production/api/deliverables/{d_assigned}/transition",
        headers={"X-CSRF-Token": csrf_ed},
        json={"to_stage": "final_delivery"},
    )
    assert r_skip.status_code == 409

    # Walk d_assigned cleanly to internal_qc; internal_qc -> revisions must NOT bill client revision count (H8)
    for st in ("rough_cut", "sound_color", "internal_qc"):
        assert client.post(f"/production/api/deliverables/{d_assigned}/transition", headers={"X-CSRF-Token": csrf_ed}, json={"to_stage": st}).status_code == 200
    r_iqc_rev = client.post(
        f"/production/api/deliverables/{d_assigned}/transition",
        headers={"X-CSRF-Token": csrf_ed},
        json={"to_stage": "revisions", "note": "Fix audio levels internally"},
    )
    assert r_iqc_rev.status_code == 200
    assert r_iqc_rev.get_json()["deliverable"]["revision_count"] == 0
    assert r_iqc_rev.get_json()["overage_triggered"] is False

    # Slack interactive: linked BD user lacks production.edit/view; linked editor cannot advance unassigned deliverable
    monkeypatch.setenv("SLACK_SIGNING_SECRET", "slack-sec-batch1")
    with app.app_context(), db_cursor(commit=True) as cur:
        cur.execute("DELETE FROM slack_user_links WHERE slack_user_id IN ('U_BD_B1', 'U_ED_B1')")
        cur.execute("INSERT INTO slack_user_links (user_id, slack_user_id) VALUES (%s, 'U_BD_B1')", (bd_user["id"],))
        cur.execute("INSERT INTO slack_user_links (user_id, slack_user_id) VALUES (%s, 'U_ED_B1')", (ed1["user_id"],))

    def post_slack(payload_dict):
        raw = json.dumps(payload_dict).encode("utf-8")
        ts = str(int(time.time()))
        sig = "v0=" + hmac.new(b"slack-sec-batch1", f"v0:{ts}:".encode() + raw, hashlib.sha256).hexdigest()
        return client.post("/api/v1/webhooks/slack/actions", data=raw, content_type="application/json", headers={"X-Slack-Request-Timestamp": ts, "X-Slack-Signature": sig})

    assert post_slack({"action": "sla_status", "slack_user_id": "U_BD_B1"}).status_code == 403
    assert post_slack({"action": "advance_stage", "slack_user_id": "U_BD_B1", "deliverable_id": d_assigned, "to_stage": "final_delivery"}).status_code == 403
    assert post_slack({"action": "advance_stage", "slack_user_id": "U_ED_B1", "deliverable_id": d_other, "to_stage": "rough_cut"}).status_code == 403

    # MCP server scoping for editor token
    with app.app_context(), db_cursor(commit=True) as cur:
        raw_tok, prefix, tok_hash = generate_mcp_token()
        cur.execute(
            "INSERT INTO mcp_tokens (label, user_id, token_prefix, token_hash, allowed_tools, created_by) VALUES ('ed1-mcp', %s, %s, %s, %s, %s)",
            (ed1["user_id"], prefix, tok_hash, ["get_production_board", "attach_deliverable_link", "advance_deliverable_stage", "log_review_comment"], ed1["user_id"]),
        )
    r_mcp_board = client.post(
        "/api/v1/mcp",
        headers={"Authorization": f"Bearer {raw_tok}"},
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "get_production_board", "arguments": {}}},
    )
    assert r_mcp_board.status_code == 200
    board_ids = {item["id"] for item in r_mcp_board.get_json()["result"]["content"][0]["json"]["deliverables"]}
    assert d_assigned in board_ids and d_other not in board_ids

    r_mcp_idor = client.post(
        "/api/v1/mcp",
        headers={"Authorization": f"Bearer {raw_tok}"},
        json={"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "advance_deliverable_stage", "arguments": {"deliverable_id": d_other, "to_stage": "rough_cut"}}},
    )
    assert r_mcp_idor.status_code == 403


def test_leave_requests_and_targeted_shift_swap_no_500(app, client):
    csrf_ed = login_as(client, "editor@storyzenic.com", "Editor!2026")
    with app.app_context():
        ed1 = query_one("SELECT id FROM employees WHERE work_email = 'editor@storyzenic.com'")
        ed2 = query_one("SELECT id FROM employees WHERE status = 'active' AND id <> %s ORDER BY id LIMIT 1", (ed1["id"],))
        assert ed2 is not None

    # Bad leave_date returns 400 instead of 500
    assert client.post(
        "/leave-calendar/api/leaves",
        headers={"X-CSRF-Token": csrf_ed},
        json={"leave_date": "not-a-date", "leave_type": "casual"},
    ).status_code == 400

    # All 4 adopted leave types persist cleanly
    leave_ids = []
    for idx, lt in enumerate(("casual", "sick", "annual", "unpaid"), start=10):
        res = client.post(
            "/leave-calendar/api/leaves",
            headers={"X-CSRF-Token": csrf_ed},
            json={"leave_date": f"2026-12-{idx:02d}", "leave_type": lt, "reason": f"Test {lt}"},
        )
        assert res.status_code == 201, res.get_data(as_text=True)
        leave_ids.append(res.get_json()["leave_request"]["id"])

    # Decide leave request uses approved_by column without UndefinedColumn 500
    csrf_pm = login_as(client, "pm@storyzenic.com", "PM!2026")
    r_dec = client.post(
        f"/leave-calendar/api/leaves/{leave_ids[0]}/decide",
        headers={"X-CSRF-Token": csrf_pm},
        json={"decision": "approved"},
    )
    assert r_dec.status_code == 200
    assert r_dec.get_json()["leave_request"]["approved_by"] is not None

    # Shift swap WITH target_employee_id uses requester_id without KeyError 500
    csrf_ed = login_as(client, "editor@storyzenic.com", "Editor!2026")
    r_sw = client.post(
        "/attendance/api/shift-swaps",
        headers={"X-CSRF-Token": csrf_ed},
        json={"requester_id": ed1["id"], "target_employee_id": ed2["id"], "swap_date": "2026-12-20", "reason": "Shoot day swap"},
    )
    assert r_sw.status_code == 201
    sw_id = r_sw.get_json()["shift_swap"]["id"]

    csrf_pm = login_as(client, "pm@storyzenic.com", "PM!2026")
    r_sw_dec = client.post(
        f"/attendance/api/shift-swaps/{sw_id}/decide",
        headers={"X-CSRF-Token": csrf_pm},
        json={"decision": "approved"},
    )
    assert r_sw_dec.status_code == 200


def test_portal_hides_internal_comments_working_links_and_iqc_buttons(app, client):
    csrf_pm = login_as(client, "pm@storyzenic.com", "PM!2026")
    with app.app_context():
        cl = query_one("SELECT id FROM clients ORDER BY id LIMIT 1")
        proj = query_one("SELECT id FROM projects WHERE client_id = %s ORDER BY id LIMIT 1", (cl["id"],))
        if not proj:
            proj = query_one("SELECT id, client_id FROM projects ORDER BY id LIMIT 1")
    r_d = client.post(
        "/production/api/deliverables",
        headers={"X-CSRF-Token": csrf_pm},
        json={"project_id": proj["id"], "title": "Portal Leak Guard Cut"},
    )
    assert r_d.status_code == 201
    did = r_d.get_json()["deliverable"]["id"]
    assert client.post(f"/production/api/deliverables/{did}/transition", headers={"X-CSRF-Token": csrf_pm}, json={"to_stage": "internal_qc"}).status_code == 200
    assert client.post(
        f"/production/api/deliverables/{did}/review-comments",
        headers={"X-CSRF-Token": csrf_pm},
        json={"timecode": "00:33", "body": "INTERNAL_SECRET_QC_NOTE_XYZ"},
    ).status_code == 201
    assert client.post(
        f"/production/api/deliverables/{did}/links",
        headers={"X-CSRF-Token": csrf_pm},
        json={"link_kind": "working_project", "version_label": "prproj", "url": "https://drive.google.com/secret-working-project"},
    ).status_code == 201

    login_as(client, "client@creatorhub.example", "Client!2026")
    portal_html = client.get("/portal").get_data(as_text=True)
    assert "INTERNAL_SECRET_QC_NOTE_XYZ" not in portal_html
    assert "secret-working-project" not in portal_html
    assert "decideCut(" not in portal_html.split("Portal Leak Guard Cut", 1)[1].split("</tr>", 1)[0]


def test_chatter_activity_rbac_and_force_pw_change_enforcement(app, client):
    csrf_ed = login_as(client, "editor@storyzenic.com", "Editor!2026")
    with app.app_context():
        inv = query_one("SELECT id FROM invoices ORDER BY id LIMIT 1")
    inv_id = inv["id"] if inv else 1
    # Editor lacks accounting.edit -> cannot schedule activity on invoice
    assert client.post(
        f"/api/chatter/invoice/{inv_id}/activity",
        headers={"X-CSRF-Token": csrf_ed},
        json={"activity_type": "follow_up", "summary": "Should be denied"},
    ).status_code == 403

    # Owner creates vendor activity -> editor cannot close it
    csrf_own = login_as(client, "owner@storyzenic.com", "StoryZenic!2026")
    r_act = client.post(
        "/api/chatter/vendor/1/activity",
        headers={"X-CSRF-Token": csrf_own},
        json={"activity_type": "follow_up", "summary": "Vendor follow up"},
    )
    assert r_act.status_code == 201
    aid = r_act.get_json()["activity"]["id"]

    csrf_ed = login_as(client, "editor@storyzenic.com", "Editor!2026")
    assert client.post(f"/api/activities/{aid}/done", headers={"X-CSRF-Token": csrf_ed}, json={}).status_code == 403

    # Owner resets BD user's password -> force_pw_change blocks normal routes until changed
    csrf_own = login_as(client, "owner@storyzenic.com", "StoryZenic!2026")
    with app.app_context():
        bd = query_one("SELECT id FROM users WHERE email = 'bd@storyzenic.com'")
    temp_pw = "TempResetPass!2026"
    r_rst = client.post(f"/admin/api/users/{bd['id']}/reset-password", headers={"X-CSRF-Token": csrf_own}, json={"temp_password": temp_pw})
    assert r_rst.status_code == 200

    client.get("/logout")
    login_csrf = get_csrf_from_html(client.get("/login").get_data(as_text=True))
    r_login = client.post("/login", data={"email": "bd@storyzenic.com", "password": temp_pw, "csrf_token": login_csrf})
    assert r_login.status_code == 302 and "/change-password" in r_login.headers["Location"]

    # Blocked from ERP pages and JSON APIs while force_pw_change is TRUE
    r_blk_page = client.get("/crm")
    assert r_blk_page.status_code == 302 and "/change-password" in r_blk_page.headers["Location"]
    cp_page = client.get("/change-password")
    assert cp_page.status_code == 200
    cp_csrf = get_csrf_from_html(cp_page.get_data(as_text=True))
    assert client.post("/crm/api/leads", headers={"X-CSRF-Token": cp_csrf}, json={"lead_name": "Blocked"}).status_code == 403

    # Completing /change-password restores full access
    new_pw = "NewStrongBD!2026"
    r_upd = client.post(
        "/change-password",
        data={"csrf_token": cp_csrf, "current_password": temp_pw, "new_password": new_pw, "confirm_password": new_pw},
    )
    assert r_upd.status_code == 302 and "/change-password" not in r_upd.headers["Location"]
    assert client.get("/crm").status_code == 200

    # Restore BD!2026 for downstream test isolation
    csrf_bd = get_csrf_from_html(client.get("/crm").get_data(as_text=True))
    assert client.post("/api/auth/change-password", headers={"X-CSRF-Token": csrf_bd}, json={"current_password": new_pw, "new_password": "BD!2026"}).status_code == 400
    assert client.post("/api/auth/change-password", headers={"X-CSRF-Token": csrf_bd}, json={"current_password": new_pw, "new_password": "BD!2026Restored1"}).status_code == 200
    with app.app_context():
        from app.auth import hash_password
        with db_cursor(commit=True) as cur:
            cur.execute("UPDATE users SET password_hash = %s, force_pw_change = FALSE WHERE id = %s", (hash_password("BD!2026"), bd["id"]))
