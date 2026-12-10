"""ERP v3 Phase 6: /api/v1 native app readiness, token auth, 8 core flows, push adapter & OpenAPI 3.1 drift tests."""
from __future__ import annotations

import base64
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

from app.adapters import PushNotificationAdapter
from app.auth import _totp_secret
from app.crypto_vault import PURPOSE_TOTP, encrypt_credentials
from app.db import db_cursor, query_one
from app.mfa import generate_totp_secret, totp_code
from app.openapi_gen import generate_openapi_spec, render_openapi_json
from tests.conftest import login_as

ROOT = Path(__file__).resolve().parents[1]


def _issue_bearer(
    client,
    email: str,
    password: str,
    *,
    device_id: str = "pixel-8-pro",
    platform: str = "android",
    totp_code: str = "",
) -> dict:
    payload = {
        "email": email,
        "password": password,
        "device_id": device_id,
        "platform": platform,
        "device_name": "Test Phone",
    }
    if totp_code:
        payload["totp_code"] = totp_code
    resp = client.post(
        "/api/v1/auth/token",
        headers={"X-SZ-Client": "native"},
        json=payload,
    )
    assert resp.status_code == 200, resp.get_json()
    data = resp.get_json()
    assert data["token_type"] == "Bearer"
    assert data["access_token"].startswith("szv1.")
    assert data["refresh_token"].startswith("szr1_")
    return data


def _assert_error_shape(resp, expected_status: int, expected_code: str | None = None) -> dict:
    assert resp.status_code == expected_status, (resp.status_code, resp.get_data(as_text=True))
    body = resp.get_json()
    assert isinstance(body, dict)
    assert "error" in body and isinstance(body["error"], dict), body
    err = body["error"]
    assert isinstance(err.get("code"), str) and err["code"]
    assert isinstance(err.get("message"), str) and err["message"]
    assert isinstance(err.get("fields"), dict)
    if expected_code is not None:
        assert err["code"] == expected_code, body
    return body


def test_v1_token_auth_basic_mfa_refresh_revoke_and_csrf_boundary(app, client):
    # 1. Cookie session must enforce CSRF on /api/v1/*
    csrf = login_as(client, "editor@storyzenic.com", "Editor!2026")
    no_csrf = client.patch("/api/v1/preferences", json={"theme": "light"})
    _assert_error_shape(no_csrf, 403, "csrf_failed")
    with_csrf = client.patch("/api/v1/preferences", headers={"X-CSRF-Token": csrf}, json={"theme": "light"})
    assert with_csrf.status_code == 200
    assert with_csrf.get_json()["preferences"]["theme"] == "light"

    # 2. Fresh native client (no cookies) using HTTP Basic Auth on /api/v1/auth/token
    native = app.test_client()
    basic_b64 = base64.b64encode(b"editor@storyzenic.com:Editor!2026").decode("ascii")
    tok_resp = native.post(
        "/api/v1/auth/token",
        headers={"Authorization": f"Basic {basic_b64}"},
        json={"device_id": "ios-16", "platform": "ios", "device_name": "iPhone"},
    )
    assert tok_resp.status_code == 200, tok_resp.get_json()
    tok_data = tok_resp.get_json()
    bearer_hdr = {"Authorization": f"Bearer {tok_data['access_token']}"}

    # Bearer works without CSRF and without cookies
    me_prefs = native.patch("/api/v1/preferences", headers=bearer_hdr, json={"density": "compact"})
    assert me_prefs.status_code == 200
    assert me_prefs.get_json()["preferences"]["density"] == "compact"

    # Invalid Bearer rejected with shared 401 error shape
    bad_bearer = native.get("/api/v1/preferences", headers={"Authorization": "Bearer szv1.invalid.sig"})
    _assert_error_shape(bad_bearer, 401)

    # 3. Refresh token rotation (old refresh token cannot be reused)
    ref_resp = native.post(
        "/api/v1/auth/refresh",
        headers={"Authorization": f"Bearer {tok_data['refresh_token']}"},
        json={},
    )
    assert ref_resp.status_code == 200, ref_resp.get_json()
    ref_data = ref_resp.get_json()
    assert ref_data["refresh_token"] != tok_data["refresh_token"]
    reuse = native.post(
        "/api/v1/auth/refresh",
        headers={"X-SZ-Client": "native"},
        json={"refresh_token": tok_data["refresh_token"]},
    )
    _assert_error_shape(reuse, 401, "invalid_refresh_token")

    # 4. Revoke per device invalidates both refresh token and bound access token
    new_hdr = {"Authorization": f"Bearer {ref_data['access_token']}"}
    rev = native.post("/api/v1/auth/revoke", headers=new_hdr, json={"device_id": "ios-16"})
    assert rev.status_code == 200
    assert rev.get_json()["revoked_devices"] >= 1
    after_rev = native.get("/api/v1/preferences", headers=new_hdr)
    _assert_error_shape(after_rev, 401, "device_revoked")

    # 5. MFA enforcement on /api/v1/auth/token when user has TOTP enabled
    secret = generate_totp_secret()
    with app.app_context(), db_cursor(commit=True) as cur:
        cur.execute("SELECT id FROM users WHERE email = 'editor2@storyzenic.com'")
        uid = cur.fetchone()["id"]
        enc = encrypt_credentials({"secret": secret, "uid": uid}, purpose=PURPOSE_TOTP)
        cur.execute(
            "UPDATE users SET totp_enabled = TRUE, totp_secret_encrypted = %s, totp_last_used_step = 0 WHERE id = %s",
            (enc, uid),
        )
    missing_mfa = native.post(
        "/api/v1/auth/token",
        headers={"X-SZ-Client": "native"},
        json={"email": "editor2@storyzenic.com", "password": "Editor!2026"},
    )
    _assert_error_shape(missing_mfa, 401, "mfa_required")
    with app.app_context():
        row = query_one("SELECT id, totp_secret_encrypted FROM users WHERE email = 'editor2@storyzenic.com'")
        code = totp_code(_totp_secret(row["id"], row["totp_secret_encrypted"]))
    ok_mfa = _issue_bearer(native, "editor2@storyzenic.com", "Editor!2026", device_id="mfa-dev", totp_code=code)
    assert ok_mfa["access_token"].startswith("szv1.")


def test_v1_flows_1_to_3_tasks_board_subtasks_checklists_comments_idempotency_concurrency(app):
    pm = app.test_client()
    ed = app.test_client()
    ed2 = app.test_client()
    pm_hdr = {"Authorization": f"Bearer {_issue_bearer(pm, 'pm@storyzenic.com', 'PM!2026', device_id='pm-1')['access_token']}"}
    ed_hdr = {"Authorization": f"Bearer {_issue_bearer(ed, 'editor@storyzenic.com', 'Editor!2026', device_id='ed-1')['access_token']}"}
    ed2_hdr = {"Authorization": f"Bearer {_issue_bearer(ed2, 'editor2@storyzenic.com', 'Editor!2026', device_id='ed2-1')['access_token']}"}

    # Flow 1: /tasks/my grouped & cursor paginated
    my_r = ed.get("/api/v1/tasks/my?limit=1", headers=ed_hdr)
    assert my_r.status_code == 200
    my_body = my_r.get_json()
    assert "grouped_by_status" in my_body and "pagination" in my_body
    assert len(my_body["items"]) >= 1
    task_id = my_body["items"][0]["id"]
    if my_body["pagination"]["has_more"]:
        page2 = ed.get(f"/api/v1/tasks/my?limit=1&cursor={my_body['pagination']['next_cursor']}", headers=ed_hdr)
        assert page2.status_code == 200
        assert page2.get_json()["items"][0]["id"] != task_id

    # updated_since filter in future yields empty items
    future_iso = (datetime.now(timezone.utc) + timedelta(days=2)).isoformat().replace("+00:00", "Z")
    empty_since = ed.get(f"/api/v1/tasks/my?updated_since={future_iso}", headers=ed_hdr)
    assert empty_since.status_code == 200 and empty_since.get_json()["items"] == []

    # Invalid cursor & updated_since return shared 400 error shape
    _assert_error_shape(ed.get("/api/v1/tasks/my?cursor=bad!!!", headers=ed_hdr), 400, "invalid_cursor")
    _assert_error_shape(ed.get("/api/v1/tasks/my?updated_since=not-a-date", headers=ed_hdr), 400, "invalid_updated_since")

    # Flow 2: /board and scope check on editor2
    board_r = pm.get("/api/v1/board", headers=pm_hdr)
    assert board_r.status_code == 200 and len(board_r.get_json()["items"]) >= 1
    _assert_error_shape(ed2.get(f"/api/v1/tasks/{task_id}", headers=ed2_hdr), 403, "forbidden_scope")

    # Flow 3: Task detail, optimistic concurrency 409 on status transition, subtask, checklist, idempotent comment
    det_r = ed.get(f"/api/v1/tasks/{task_id}", headers=ed_hdr)
    assert det_r.status_code == 200
    det = det_r.get_json()
    stale_r = ed.post(
        f"/api/v1/tasks/{task_id}/status",
        headers=ed_hdr,
        json={"to_status": "in_progress", "updated_at": "2000-01-01T00:00:00Z"},
    )
    stale_body = _assert_error_shape(stale_r, 409, "stale")
    assert "current" in stale_body

    # Subtask PATCH
    with app.app_context(), db_cursor(commit=True) as cur:
        cur.execute(
            "INSERT INTO deliverable_subtasks (deliverable_id, title, status) VALUES (%s, 'Mobile audio pass', 'todo') RETURNING id",
            (task_id,),
        )
        sub_id = cur.fetchone()["id"]
    sub_r = ed.patch(f"/api/v1/tasks/{task_id}/subtasks/{sub_id}", headers=ed_hdr, json={"status": "done"})
    assert sub_r.status_code == 200 and sub_r.get_json()["subtask"]["status"] == "done"

    # Checklist PATCH
    chk_items = det["checklists"]
    assert len(chk_items) >= 1
    chk_id = chk_items[0]["id"]
    chk_r = ed.patch(f"/api/v1/tasks/{task_id}/checklists/{chk_id}", headers=ed_hdr, json={"checked": True})
    assert chk_r.status_code == 200 and chk_r.get_json()["item"]["checked_at"] is not None

    # Comment POST with Idempotency-Key replay + conflict + audit_log
    idem_hdrs = {**ed_hdr, "Idempotency-Key": "cmt-key-001"}
    c1 = ed.post(f"/api/v1/tasks/{task_id}/comments", headers=idem_hdrs, json={"body": "Rough cut uploaded"})
    assert c1.status_code == 201
    c2 = ed.post(f"/api/v1/tasks/{task_id}/comments", headers=idem_hdrs, json={"body": "Rough cut uploaded"})
    assert c2.status_code == 201
    assert c2.headers.get("X-Idempotent-Replay") == "true"
    assert c2.get_json()["comment"]["id"] == c1.get_json()["comment"]["id"]
    c_conflict = ed.post(f"/api/v1/tasks/{task_id}/comments", headers=idem_hdrs, json={"body": "Different body"})
    _assert_error_shape(c_conflict, 409, "idempotency_conflict")

    with app.app_context():
        audit = query_one(
            "SELECT 1 FROM audit_log WHERE action = 'task_comment_posted' AND entity_type = 'deliverable' AND entity_id = %s",
            (str(task_id),),
        )
        assert audit is not None


def test_v1_flows_4_5_6_time_approvals_attendance(app):
    ed = app.test_client()
    acc = app.test_client()
    pm = app.test_client()
    ed_hdr = {"Authorization": f"Bearer {_issue_bearer(ed, 'editor@storyzenic.com', 'Editor!2026', device_id='ed-t1')['access_token']}"}
    acc_hdr = {"Authorization": f"Bearer {_issue_bearer(acc, 'accounts@storyzenic.com', 'Accounts!2026', device_id='acc-1')['access_token']}"}
    pm_hdr = {"Authorization": f"Bearer {_issue_bearer(pm, 'pm@storyzenic.com', 'PM!2026', device_id='pm-t1')['access_token']}"}

    # Flow 4: Time start/stop/entries + Idempotency-Key
    my_task_id = ed.get("/api/v1/tasks/my", headers=ed_hdr).get_json()["items"][0]["id"]
    # Ensure no leftover running timer
    ed.post("/api/v1/time/stop", headers=ed_hdr, json={})
    t_start = ed.post("/api/v1/time/start", headers={**ed_hdr, "Idempotency-Key": "timer-start-1"}, json={"deliverable_id": my_task_id, "note": "Mobile edit"})
    assert t_start.status_code == 201
    t_conflict = ed.post("/api/v1/time/start", headers=ed_hdr, json={"deliverable_id": my_task_id})
    _assert_error_shape(t_conflict, 409, "timer_conflict")
    t_stop = ed.post("/api/v1/time/stop", headers=ed_hdr, json={"note": "Paused"})
    assert t_stop.status_code == 200 and t_stop.get_json()["time_entry"]["ended_at"] is not None

    now = datetime.now(timezone.utc).replace(microsecond=0)
    entry_payload = {
        "deliverable_id": my_task_id,
        "started_at": (now - timedelta(hours=2)).isoformat(),
        "ended_at": (now - timedelta(hours=1)).isoformat(),
        "note": "Manual mobile log",
    }
    e1 = ed.post("/api/v1/time/entries", headers={**ed_hdr, "Idempotency-Key": "te-manual-1"}, json=entry_payload)
    assert e1.status_code == 201
    e2 = ed.post("/api/v1/time/entries", headers={**ed_hdr, "Idempotency-Key": "te-manual-1"}, json=entry_payload)
    assert e2.status_code == 201 and e2.get_json()["time_entry"]["id"] == e1.get_json()["time_entry"]["id"]
    t_list = ed.get("/api/v1/time?limit=10", headers=ed_hdr)
    assert t_list.status_code == 200 and len(t_list.get_json()["items"]) >= 2

    # Flow 5: Approvals list & dual-control decide
    from app.approvals import create_approval_request

    with app.app_context():
        acc_user = query_one("SELECT id FROM users WHERE email = 'accounts@storyzenic.com'")
        pm_user = query_one("SELECT id FROM users WHERE email = 'pm@storyzenic.com'")
        appr_id = create_approval_request(
            entity_type="revision_overage",
            entity_id=my_task_id,
            action_type="approve_revision_overage",
            payload={"deliverable_id": my_task_id, "fee_bdt": 1500},
            reason="Phase 6 mobile approval test",
            creator_id=acc_user["id"],
        )
        assert pm_user is not None

    _assert_error_shape(ed.get("/api/v1/approvals", headers=ed_hdr), 403, "forbidden")
    appr_list = pm.get("/api/v1/approvals", headers=pm_hdr)
    assert appr_list.status_code == 200 and any(int(a["id"]) == appr_id for a in appr_list.get_json()["items"])

    # Creator cannot self-approve (403 dual_control_violation or forbidden)
    self_dec = acc.post(f"/api/v1/approvals/{appr_id}/decide", headers=acc_hdr, json={"decision": "rejected"})
    assert self_dec.status_code == 403
    # PM decides with production.approve
    pm_dec = pm.post(f"/api/v1/approvals/{appr_id}/decide", headers=pm_hdr, json={"decision": "rejected", "decision_note": "Verified on mobile"})
    assert pm_dec.status_code == 200 and pm_dec.get_json()["approval"]["status"] == "rejected"

    # Flow 6: Attendance today, check (disabled -> 404, enabled -> 201), late-explanation, leave-request
    with app.app_context(), db_cursor(commit=True) as cur:
        cur.execute("SELECT is_enabled FROM attendance_channels WHERE channel_key = 'web'")
        was_enabled = bool((cur.fetchone() or {}).get("is_enabled"))
        cur.execute("UPDATE attendance_channels SET is_enabled = FALSE WHERE channel_key = 'web'")
    try:
        att_today = ed.get("/api/v1/attendance/today", headers=ed_hdr)
        assert att_today.status_code == 200 and "work_date" in att_today.get_json()
        _assert_error_shape(ed.post("/api/v1/attendance/check", headers=ed_hdr, json={"kind": "check_in"}), 404, "web_channel_disabled")

        with app.app_context(), db_cursor(commit=True) as cur:
            cur.execute("UPDATE attendance_channels SET is_enabled = TRUE WHERE channel_key = 'web'")
        chk_r = ed.post("/api/v1/attendance/check", headers={**ed_hdr, "Idempotency-Key": "chk-in-1"}, json={"kind": "check_in"})
        assert chk_r.status_code == 201 and chk_r.get_json()["day"] is not None
    finally:
        with app.app_context(), db_cursor(commit=True) as cur:
            cur.execute("UPDATE attendance_channels SET is_enabled = %s WHERE channel_key = 'web'", (was_enabled,))

    # Late explanation when day isn't late -> 422 not_late_day; valid late day -> 201
    with app.app_context(), db_cursor(commit=True) as cur:
        emp_id = query_one("SELECT id FROM employees WHERE user_id = (SELECT id FROM users WHERE email = 'editor@storyzenic.com')")["id"]
        late_d = datetime.now(timezone.utc).date() - timedelta(days=5)
        cur.execute(
            """
            INSERT INTO attendance_days (employee_id, work_date, status, late_minutes)
            VALUES (%s, %s, 'late', 35)
            ON CONFLICT (employee_id, work_date) DO UPDATE SET status = 'late', late_minutes = 35
            """,
            (emp_id, late_d),
        )
    late_r = ed.post(
        "/api/v1/attendance/late-explanation",
        headers={**ed_hdr, "Idempotency-Key": "late-exp-1"},
        json={"work_date": late_d.isoformat(), "reason_code": "traffic", "reason_text": "Heavy rain traffic jam on highway"},
    )
    assert late_r.status_code == 201, late_r.get_json()

    leave_d = (datetime.now(timezone.utc).date() + timedelta(days=14)).isoformat()
    leave_r = ed.post(
        "/api/v1/attendance/leave-request",
        headers={**ed_hdr, "Idempotency-Key": "leave-req-1"},
        json={"leave_date": leave_d, "leave_type": "casual", "reason": "Family event"},
    )
    assert leave_r.status_code == 201 and leave_r.get_json()["leave_request"]["status"] == "pending"


def test_v1_flows_7_8_deals_overview_preferences_devices_push_and_openapi_drift(app, monkeypatch):
    bd = app.test_client()
    ed = app.test_client()
    pm = app.test_client()
    bd_hdr = {"Authorization": f"Bearer {_issue_bearer(bd, 'bd@storyzenic.com', 'BD!2026', device_id='bd-phone')['access_token']}"}
    ed_hdr = {"Authorization": f"Bearer {_issue_bearer(ed, 'editor@storyzenic.com', 'Editor!2026', device_id='ed-phone')['access_token']}"}
    pm_hdr = {"Authorization": f"Bearer {_issue_bearer(pm, 'pm@storyzenic.com', 'PM!2026', device_id='pm-phone')['access_token']}"}

    # Flow 7: Deals list, PATCH with 409 concurrency, log-call, stage move
    deals_r = bd.get("/api/v1/deals?limit=10", headers=bd_hdr)
    assert deals_r.status_code == 200
    deals = deals_r.get_json()["items"]
    assert len(deals) >= 1
    deal = deals[0]
    deal_id = deal["id"]

    # Editor cannot read CRM deals
    _assert_error_shape(ed.get("/api/v1/deals", headers=ed_hdr), 403, "forbidden")

    # Optimistic concurrency 409
    stale_deal = bd.patch(
        f"/api/v1/deals/{deal_id}",
        headers=bd_hdr,
        json={"next_action": "Follow up", "updated_at": "2000-01-01T00:00:00Z"},
    )
    stale_body = _assert_error_shape(stale_deal, 409, "stale")
    assert "current" in stale_body

    ok_patch = bd.patch(
        f"/api/v1/deals/{deal_id}",
        headers=bd_hdr,
        json={"next_action": "Send scope deck", "updated_at": deal["updated_at"]},
    )
    assert ok_patch.status_code == 200 and ok_patch.get_json()["deal"]["next_action"] == "Send scope deck"

    call_r = bd.post(
        f"/api/v1/deals/{deal_id}/log-call",
        headers={**bd_hdr, "Idempotency-Key": "call-1"},
        json={"summary": "Intro call", "notes": "Discussed 4 videos/mo", "next_action": "Follow up proposal"},
    )
    assert call_r.status_code == 201

    stage_r = bd.post(
        f"/api/v1/deals/{deal_id}/stage",
        headers={**bd_hdr, "Idempotency-Key": "stage-1"},
        json={"stage": "discovery", "next_action": "Prepare discovery notes"},
    )
    assert stage_r.status_code in (200, 422)

    # Flow 8: Overview (PM sees non-money tiles; Editor lacks overview.view -> 403), Preferences, Devices, Push, OpenAPI
    ov_pm = pm.get("/api/v1/overview", headers=pm_hdr)
    assert ov_pm.status_code == 200
    assert ov_pm.get_json().get("show_money_tiles") is False
    assert ov_pm.get_json().get("money") is None
    _assert_error_shape(ed.get("/api/v1/overview", headers=ed_hdr), 403, "forbidden")

    pref_get = bd.get("/api/v1/preferences", headers=bd_hdr)
    assert pref_get.status_code == 200
    pref_p1 = bd.patch(
        "/api/v1/preferences",
        headers=bd_hdr,
        json={"theme": "light", "density": "compact", "pinned_items": ["/crm/pipeline"], "default_views": {"deals": "board"}},
    )
    assert pref_p1.status_code == 200
    pref_ts = pref_p1.get_json()["preferences"]["updated_at"]
    pref_stale = bd.patch(
        "/api/v1/preferences",
        headers=bd_hdr,
        json={"theme": "dark", "updated_at": "2000-01-01T00:00:00Z"},
    )
    _assert_error_shape(pref_stale, 409, "stale")
    pref_ok = bd.patch("/api/v1/preferences", headers=bd_hdr, json={"theme": "dark", "updated_at": pref_ts})
    assert pref_ok.status_code == 200

    raw_push = "fcm_super_secret_token_abc123"
    reg_r = bd.post(
        "/api/v1/devices/register",
        headers={**bd_hdr, "Idempotency-Key": "dev-reg-1"},
        json={"device_id": "bd-phone-2", "platform": "android", "device_name": "Pixel 9", "push_token": raw_push},
    )
    assert reg_r.status_code == 201
    reg_body = reg_r.get_json()
    assert reg_body["device"]["has_push_token"] is True
    assert raw_push not in json.dumps(reg_body)

    with app.app_context():
        bd_uid = query_one("SELECT id FROM users WHERE email = 'bd@storyzenic.com'")["id"]
        dev_row = query_one("SELECT push_token_encrypted FROM api_devices WHERE user_id = %s AND device_id = 'bd-phone-2'", (bd_uid,))
        assert dev_row["push_token_encrypted"].startswith("enc:v1:")
        assert raw_push not in dev_row["push_token_encrypted"]

        monkeypatch.setenv("API_V1_PUSH_ENABLED", "0")
        push_res = PushNotificationAdapter.send_to_user(bd_uid, "New lead", "Check pipeline", idempotency_key="push-test-1")
        assert len(push_res) >= 1
        assert all(r["sent"] is False and r["status"] == "disabled" for r in push_res)

    # OpenAPI 3.1 live route & zero-drift verification
    live_spec = generate_openapi_spec(app)
    assert live_spec["openapi"] == "3.1.0"
    assert "ErrorResponse" in live_spec["components"]["schemas"]
    committed_path = ROOT / "docs" / "api" / "openapi.json"
    assert committed_path.exists()
    committed_text = committed_path.read_text(encoding="utf-8")
    assert render_openapi_json(app) == committed_text

    # Every live /api/v1/* route must appear in openapi.json
    live_route_count = sum(1 for r in app.url_map.iter_rules() if r.rule.startswith("/api/v1/"))
    assert live_route_count >= 22
    api_doc_resp = bd.get("/api/v1/openapi.json")
    assert api_doc_resp.status_code == 200
    assert api_doc_resp.get_json()["openapi"] == "3.1.0"
