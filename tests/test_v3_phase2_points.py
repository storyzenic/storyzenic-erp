"""ERP v3 Phase 2 tests: Gamification rules R1-R12, auto-confirm worker, dual-control adjustments & disputes."""
from __future__ import annotations

from datetime import timedelta

import psycopg
import pytest

from tests.conftest import login_as

OWNER = ("owner@storyzenic.com", "StoryZenic!2026")
ACCOUNTS = ("accounts@storyzenic.com", "Accounts!2026")
PM = ("pm@storyzenic.com", "PM!2026")
EDITOR = ("editor@storyzenic.com", "Editor!2026")
EDITOR2 = ("editor2@storyzenic.com", "Editor!2026")
BD = ("bd@storyzenic.com", "BD!2026")


def _h(csrf: str) -> dict[str, str]:
    return {"X-CSRF-Token": csrf}


def _ctx(app) -> dict[str, int]:
    with app.app_context():
        from app.db import query_one

        proj = query_one("SELECT id, client_id FROM projects ORDER BY id LIMIT 1")
        ed1 = query_one("SELECT id, user_id FROM employees WHERE employee_code = 'SZ-004'")
        ed2 = query_one("SELECT id, user_id FROM employees WHERE employee_code = 'SZ-005'")
        pm = query_one("SELECT id, user_id FROM employees WHERE employee_code = 'SZ-003'")
        own = query_one("SELECT id, user_id FROM employees WHERE employee_code = 'SZ-001'")
        wt = query_one("SELECT key, points FROM work_types WHERE is_active = TRUE ORDER BY points DESC LIMIT 1")
        st = query_one("SELECT key, points FROM subtask_types WHERE is_active = TRUE ORDER BY points DESC LIMIT 1")
        return {
            "project_id": int(proj["id"]),
            "client_id": int(proj["client_id"]),
            "ed1_emp_id": int(ed1["id"]),
            "ed1_user_id": int(ed1["user_id"]),
            "ed2_emp_id": int(ed2["id"]),
            "ed2_user_id": int(ed2["user_id"]),
            "pm_emp_id": int(pm["id"]),
            "pm_user_id": int(pm["user_id"]),
            "owner_emp_id": int(own["id"]),
            "owner_user_id": int(own["user_id"]),
            "wt_key": str(wt["key"]),
            "wt_pts": float(wt["points"]),
            "st_key": str(st["key"]),
            "st_pts": float(st["points"]),
        }


def _make_deliverable(
    app,
    *,
    editor_emp_id: int | None,
    status: str = "in_review",
    stage: str = "internal_qc",
    work_type_key: str = "short_form",
    title: str = "Phase 2 Points Cut",
    with_links: bool = True,
) -> int:
    with app.app_context():
        from app.db import db_cursor, query_one
        from app.utils import utc_now

        proj = query_one("SELECT id, client_id FROM projects ORDER BY id LIMIT 1")
        now = utc_now()
        with db_cursor(commit=True) as cur:
            cur.execute(
                """
                INSERT INTO deliverables
                    (project_id, client_id, title, stage, status, assigned_editor_id,
                     work_type_key, included_revisions_snapshot, revision_count, sla_hours,
                     footage_received_at, due_at)
                VALUES (%s, %s, %s, %s, %s, %s, %s, 2, 0, 48, %s, %s)
                RETURNING id
                """,
                (
                    proj["id"],
                    proj["client_id"],
                    title,
                    stage,
                    status,
                    editor_emp_id,
                    work_type_key,
                    now - timedelta(hours=3),
                    now + timedelta(hours=48),
                ),
            )
            did = int(cur.fetchone()["id"])
            if with_links:
                cur.execute(
                    """
                    INSERT INTO asset_links (deliverable_id, link_kind, url, version_label)
                    VALUES (%s, 'review_v', 'https://drive.google.com/file/d/p2-rev/view', 'v1'),
                           (%s, 'final_delivery', 'https://drive.google.com/file/d/p2-fin/view', 'final')
                    """,
                    (did, did),
                )
            return did


def _make_subtask(
    app,
    deliv_id: int,
    *,
    assignee_emp_id: int,
    subtask_type_key: str,
    status: str = "done",
    title: str = "Typed Subtask",
    points_override: float | None = 2.0,
) -> int:
    with app.app_context():
        from app.db import db_cursor

        with db_cursor(commit=True) as cur:
            cur.execute(
                """
                INSERT INTO deliverable_subtasks
                    (deliverable_id, title, status, assignee_employee_id, subtask_type_key, points_override)
                VALUES (%s, %s, %s, %s, %s, %s)
                RETURNING id
                """,
                (deliv_id, title, status, assignee_emp_id, subtask_type_key, points_override),
            )
            return int(cur.fetchone()["id"])


def test_gamification_off_leaves_v2_untouched(app, client, monkeypatch):
    monkeypatch.delenv("GAMIFICATION_ENGINE", raising=False)
    monkeypatch.setenv("BOARD_STATUS_MODEL", "v3")
    ctx = _ctx(app)
    did = _make_deliverable(app, editor_emp_id=ctx["ed1_emp_id"], work_type_key=ctx["wt_key"])

    csrf_pm = login_as(client, *PM)
    res = client.post(
        f"/production/api/v3/deliverables/{did}/transition",
        headers=_h(csrf_pm),
        json={"to_status": "delivered"},
    )
    assert res.status_code == 200

    res2 = client.post(
        f"/production/api/v3/deliverables/{did}/transition",
        headers=_h(csrf_pm),
        json={"to_status": "completed"},
    )
    assert res2.status_code == 200

    with app.app_context():
        from app.db import query_one
        from app.gamification import gamification_mode, is_gamification_active, run_gamification_auto_confirm

        assert gamification_mode() == "off"
        assert is_gamification_active() is False
        assert query_one("SELECT COUNT(*) AS c FROM point_awards WHERE deliverable_id = %s", (did,))["c"] == 0
        assert run_gamification_auto_confirm() == {"confirmed": 0}

    csrf_own = login_as(client, *OWNER)
    r_adj = client.post(
        "/points/api/adjustments",
        headers=_h(csrf_own),
        json={"employee_id": ctx["ed1_emp_id"], "points": 5, "reason": "Blocked when engine is off"},
    )
    assert r_adj.status_code == 409


def test_r1_to_r6_r11_delivered_reopen_subtasks_and_fault_scope(app, client, monkeypatch):
    monkeypatch.setenv("GAMIFICATION_ENGINE", "shadow")
    monkeypatch.setenv("BOARD_STATUS_MODEL", "v3")
    ctx = _ctx(app)

    did = _make_deliverable(app, editor_emp_id=ctx["ed1_emp_id"], work_type_key=ctx["wt_key"])
    sub_done = _make_subtask(app, did, assignee_emp_id=ctx["ed2_emp_id"], subtask_type_key=ctx["st_key"], status="done")
    sub_late = _make_subtask(app, did, assignee_emp_id=ctx["ed2_emp_id"], subtask_type_key=ctx["st_key"], status="todo", title="Late Subtask")

    # R1 & R3: First delivered -> provisional award on deliverable + done typed subtask
    csrf_pm = login_as(client, *PM)
    r_deliv = client.post(
        f"/production/api/v3/deliverables/{did}/transition",
        headers=_h(csrf_pm),
        json={"to_status": "delivered"},
    )
    assert r_deliv.status_code == 200

    with app.app_context():
        from app.db import query_all, query_one

        aw_main = query_one(
            "SELECT * FROM point_awards WHERE source_kind = 'deliverable' AND source_id = %s AND employee_id = %s",
            (did, ctx["ed1_emp_id"]),
        )
        assert aw_main is not None
        assert float(aw_main["points"]) == pytest.approx(ctx["wt_pts"])
        assert aw_main["state"] == "provisional"

        aw_sub1 = query_one(
            "SELECT * FROM point_awards WHERE source_kind = 'subtask' AND source_id = %s",
            (sub_done,),
        )
        assert aw_sub1 is not None
        assert float(aw_sub1["points"]) == pytest.approx(2.0)
        assert aw_sub1["state"] == "provisional"
        assert query_one("SELECT 1 FROM point_awards WHERE source_kind = 'subtask' AND source_id = %s", (sub_late,)) is None

    # R4: Marking typed subtask done while deliverable is already delivered awards provisionally
    r_sub_done = client.patch(
        f"/work/api/subtasks/{sub_late}",
        headers=_h(csrf_pm),
        json={"status": "done"},
    )
    assert r_sub_done.status_code == 200
    with app.app_context():
        from app.db import query_one

        aw_sub2 = query_one("SELECT * FROM point_awards WHERE source_kind = 'subtask' AND source_id = %s", (sub_late,))
        assert aw_sub2 is not None
        assert aw_sub2["state"] == "provisional"

    # Missing revision_cause on delivered -> client_feedback returns 422
    r_missing_cause = client.post(
        f"/production/api/v3/deliverables/{did}/transition",
        headers=_h(csrf_pm),
        json={"to_status": "client_feedback", "note": "Client left comments"},
    )
    assert r_missing_cause.status_code == 422
    assert r_missing_cause.get_json()["code"] == "revision_cause_required"

    # R6: client_change keeps ALL provisional points
    r_client_chg = client.post(
        f"/production/api/v3/deliverables/{did}/transition",
        headers=_h(csrf_pm),
        json={"to_status": "client_feedback", "revision_cause": "client_change", "note": "Client changed CTA"},
    )
    assert r_client_chg.status_code == 200
    # Move back through in_revision -> in_review -> delivered (R2: must NOT double-award!)
    assert client.post(f"/production/api/v3/deliverables/{did}/transition", headers=_h(csrf_pm), json={"to_status": "in_revision"}).status_code == 200
    assert client.post(f"/production/api/v3/deliverables/{did}/transition", headers=_h(csrf_pm), json={"to_status": "in_review"}).status_code == 200
    assert client.post(f"/production/api/v3/deliverables/{did}/transition", headers=_h(csrf_pm), json={"to_status": "delivered"}).status_code == 200

    with app.app_context():
        from app.db import query_all, query_one

        rows = query_all("SELECT id, state FROM point_awards WHERE deliverable_id = %s", (did,))
        assert len(rows) == 3  # 1 main + 2 subtasks, ZERO duplicates (R2)
        assert all(r["state"] == "provisional" for r in rows)

    # R11: If PM is an affected employee (e.g. assigned to a subtask), PM cannot set revision cause on that task!
    sub_pm = _make_subtask(app, did, assignee_emp_id=ctx["pm_emp_id"], subtask_type_key=ctx["st_key"], status="done", title="PM Subtask")
    assert sub_pm > 0
    r_r11 = client.post(
        f"/production/api/v3/deliverables/{did}/transition",
        headers=_h(csrf_pm),
        json={
            "to_status": "in_revision",
            "revision_cause": "editor_error",
            "fault_scope": {"main": True, "subtask_ids": []},
            "note": "Self-affected PM trying to blame",
        },
    )
    assert r_r11.status_code == 403
    assert r_r11.get_json()["code"] == "self_cause_forbidden"

    # R5: Another production.approve user (Owner) sets editor_error targeting ONLY subtask `sub_late`
    csrf_own = login_as(client, *OWNER)
    r_err_sub = client.post(
        f"/production/api/v3/deliverables/{did}/transition",
        headers=_h(csrf_own),
        json={
            "to_status": "in_revision",
            "revision_cause": "editor_error",
            "fault_scope": {"main": False, "subtask_ids": [sub_late]},
            "note": "Audio glitch on subtask only",
        },
    )
    assert r_err_sub.status_code == 200
    with app.app_context():
        from app.db import query_one

        assert query_one("SELECT state FROM point_awards WHERE source_kind = 'deliverable' AND source_id = %s", (did,))["state"] == "provisional"
        assert query_one("SELECT state FROM point_awards WHERE source_kind = 'subtask' AND source_id = %s", (sub_done,))["state"] == "provisional"
        assert query_one("SELECT state FROM point_awards WHERE source_kind = 'subtask' AND source_id = %s", (sub_late,))["state"] == "forfeited"


def test_r7_r8_r9_rejected_fasttrack_and_auto_confirm_worker(app, client, monkeypatch):
    monkeypatch.setenv("GAMIFICATION_ENGINE", "on")
    monkeypatch.setenv("BOARD_STATUS_MODEL", "v3")
    ctx = _ctx(app)

    # R7: rejected forfeits provisional awards
    d_rej = _make_deliverable(app, editor_emp_id=ctx["ed1_emp_id"], work_type_key=ctx["wt_key"], title="Rejected Cut")
    csrf_pm = login_as(client, *PM)
    assert client.post(f"/production/api/v3/deliverables/{d_rej}/transition", headers=_h(csrf_pm), json={"to_status": "delivered"}).status_code == 200
    assert client.post(
        f"/production/api/v3/deliverables/{d_rej}/transition",
        headers=_h(csrf_pm),
        json={"to_status": "rejected", "reason": "Client cancelled campaign entirely"},
    ).status_code == 200
    with app.app_context():
        from app.db import query_one

        assert query_one("SELECT state FROM point_awards WHERE source_kind = 'deliverable' AND source_id = %s", (d_rej,))["state"] == "forfeited"

    # R9: Fast-track in_review -> completed awards AND immediately confirms
    d_fast = _make_deliverable(app, editor_emp_id=ctx["ed1_emp_id"], work_type_key=ctx["wt_key"], title="Fast Track Cut")
    assert client.post(f"/production/api/v3/deliverables/{d_fast}/transition", headers=_h(csrf_pm), json={"to_status": "completed"}).status_code == 200
    with app.app_context():
        from app.db import query_one

        aw_fast = query_one("SELECT state, confirmed_at FROM point_awards WHERE source_kind = 'deliverable' AND source_id = %s", (d_fast,))
        assert aw_fast["state"] == "confirmed"
        assert aw_fast["confirmed_at"] is not None

    # R8: Worker auto-confirm after gamification.auto_confirm_days (7 days default)
    d_old = _make_deliverable(app, editor_emp_id=ctx["ed1_emp_id"], work_type_key=ctx["wt_key"], title="Old Delivered Cut")
    d_fresh = _make_deliverable(app, editor_emp_id=ctx["ed2_emp_id"], work_type_key=ctx["wt_key"], title="Fresh Delivered Cut")
    assert client.post(f"/production/api/v3/deliverables/{d_old}/transition", headers=_h(csrf_pm), json={"to_status": "delivered"}).status_code == 200
    assert client.post(f"/production/api/v3/deliverables/{d_fresh}/transition", headers=_h(csrf_pm), json={"to_status": "delivered"}).status_code == 200

    with app.app_context():
        from app.db import db_cursor, query_one
        from app.gamification import run_gamification_auto_confirm

        with db_cursor(commit=True) as cur:
            cur.execute(
                "UPDATE point_awards SET delivered_at = NOW() - INTERVAL '8 days' WHERE deliverable_id = %s",
                (d_old,),
            )
            cur.execute(
                "UPDATE point_awards SET delivered_at = NOW() - INTERVAL '2 days' WHERE deliverable_id = %s",
                (d_fresh,),
            )

        res = run_gamification_auto_confirm()
        assert res["confirmed"] >= 1
        assert query_one("SELECT state FROM point_awards WHERE deliverable_id = %s", (d_old,))["state"] == "confirmed"
        assert query_one("SELECT state FROM point_awards WHERE deliverable_id = %s", (d_fresh,))["state"] == "provisional"


def test_r10_dual_control_points_adjustment_and_negative_guard(app, client, test_db_url, monkeypatch):
    monkeypatch.setenv("GAMIFICATION_ENGINE", "on")
    ctx = _ctx(app)

    # Editor cannot request adjustment
    csrf_ed = login_as(client, *EDITOR)
    r_forbid = client.post(
        "/points/api/adjustments",
        headers=_h(csrf_ed),
        json={"employee_id": ctx["ed1_emp_id"], "points": 5, "reason": "Self bonus attempt"},
    )
    assert r_forbid.status_code == 403

    # PM requests +12.5 adjustment for ed1
    csrf_pm = login_as(client, *PM)
    r_req = client.post(
        "/points/api/adjustments",
        headers=_h(csrf_pm),
        json={"employee_id": ctx["ed1_emp_id"], "points": 12.5, "reason": "Manual bonus for weekend rush turnaround"},
    )
    assert r_req.status_code == 202
    app_id = r_req.get_json()["pending_approval_id"]

    # Self-approval by PM fails
    r_self_app = client.post(f"/admin/api/approvals/{app_id}/decide", headers=_h(csrf_pm), json={"decision": "approved"})
    assert r_self_app.status_code in (403, 409)

    # Owner approves -> creates confirmed adjustment award
    csrf_own = login_as(client, *OWNER)
    r_ok = client.post(f"/admin/api/approvals/{app_id}/decide", headers=_h(csrf_own), json={"decision": "approved"})
    assert r_ok.status_code == 200

    # Negative adjustment allowed for source_kind='adjustment', disallowed for 'deliverable'
    csrf_pm = login_as(client, *PM)
    r_neg = client.post(
        "/points/api/adjustments",
        headers=_h(csrf_pm),
        json={"employee_id": ctx["ed1_emp_id"], "points": -3, "reason": "Manual deduction for missed handoff SLA"},
    )
    assert r_neg.status_code == 202
    neg_id = r_neg.get_json()["pending_approval_id"]
    csrf_own = login_as(client, *OWNER)
    assert client.post(f"/admin/api/approvals/{neg_id}/decide", headers=_h(csrf_own), json={"decision": "approved"}).status_code == 200

    with psycopg.connect(test_db_url) as conn:
        with pytest.raises(psycopg.errors.CheckViolation):
            conn.execute(
                """
                INSERT INTO point_awards (employee_id, source_kind, source_id, points, state)
                VALUES (%s, 'deliverable', 999999, -2.00, 'provisional')
                """,
                (ctx["ed1_emp_id"],),
            )
        conn.rollback()


def test_r12_work_type_lock_after_in_progress(app, client, monkeypatch):
    monkeypatch.setenv("GAMIFICATION_ENGINE", "on")
    monkeypatch.setenv("BOARD_STATUS_MODEL", "v3")
    ctx = _ctx(app)

    did = _make_deliverable(app, editor_emp_id=ctx["ed1_emp_id"], status="to_do", stage="footage_received", work_type_key="short_form")
    csrf_ed = login_as(client, *EDITOR)

    # Before in_progress, work_type_key change is allowed without special reason
    upd1 = client.get(f"/production/api/v3/deliverables/{did}/detail").get_json()["deliverable"]["updated_at"]
    r_before = client.patch(
        f"/production/api/v3/deliverables/{did}",
        headers=_h(csrf_ed),
        json={"work_type_key": ctx["wt_key"], "updated_at": upd1},
    )
    assert r_before.status_code == 200

    # Move deliverable to in_progress
    csrf_pm = login_as(client, *PM)
    assert client.post(f"/production/api/v3/deliverables/{did}/transition", headers=_h(csrf_pm), json={"to_status": "in_progress"}).status_code == 200

    # Editor (no production.approve) cannot change work_type_key after start
    csrf_ed = login_as(client, *EDITOR)
    upd2 = client.get(f"/production/api/v3/deliverables/{did}/detail").get_json()["deliverable"]["updated_at"]
    r_ed_after = client.patch(
        f"/production/api/v3/deliverables/{did}",
        headers=_h(csrf_ed),
        json={"work_type_key": "short_form", "reason": "Trying to switch", "updated_at": upd2},
    )
    assert r_ed_after.status_code == 403

    # PM without reason -> 400
    csrf_pm = login_as(client, *PM)
    r_no_reason = client.patch(
        f"/production/api/v3/deliverables/{did}",
        headers=_h(csrf_pm),
        json={"work_type_key": "short_form", "updated_at": upd2},
    )
    assert r_no_reason.status_code == 400

    # PM with reason -> 200
    r_pm_ok = client.patch(
        f"/production/api/v3/deliverables/{did}",
        headers=_h(csrf_pm),
        json={"work_type_key": "short_form", "reason": "Client downgraded scope to single short", "updated_at": upd2},
    )
    assert r_pm_ok.status_code == 200


def test_cause_dispute_contest_once_and_reinstate(app, client, monkeypatch):
    monkeypatch.setenv("GAMIFICATION_ENGINE", "on")
    monkeypatch.setenv("BOARD_STATUS_MODEL", "v3")
    ctx = _ctx(app)

    did = _make_deliverable(app, editor_emp_id=ctx["ed1_emp_id"], work_type_key=ctx["wt_key"], title="Disputed Cut")
    csrf_pm = login_as(client, *PM)
    assert client.post(f"/production/api/v3/deliverables/{did}/transition", headers=_h(csrf_pm), json={"to_status": "delivered"}).status_code == 200
    assert client.post(
        f"/production/api/v3/deliverables/{did}/transition",
        headers=_h(csrf_pm),
        json={
            "to_status": "in_revision",
            "revision_cause": "editor_error",
            "fault_scope": {"main": True, "subtask_ids": []},
            "note": "PM blamed editor for brief change",
        },
    ).status_code == 200

    # Unrelated editor2 cannot contest ed1's task
    csrf_ed2 = login_as(client, *EDITOR2)
    r_other = client.post(
        "/points/api/disputes",
        headers=_h(csrf_ed2),
        json={"deliverable_id": did, "note": "Not my deliverable anyway"},
    )
    assert r_other.status_code == 403

    # ed1 contests once -> 201
    csrf_ed1 = login_as(client, *EDITOR)
    r_contest = client.post(
        "/points/api/disputes",
        headers=_h(csrf_ed1),
        json={"deliverable_id": did, "note": "Script did not specify B-roll order"},
    )
    assert r_contest.status_code == 201
    dispute_id = r_contest.get_json()["dispute"]["id"]

    # Contesting a second time -> 409
    r_dup = client.post(
        "/points/api/disputes",
        headers=_h(csrf_ed1),
        json={"deliverable_id": did, "note": "Trying again"},
    )
    assert r_dup.status_code == 409

    # PM lacks people.approve -> 403; even if PM had people.approve, PM set the cause!
    r_pm_decide = client.post(
        f"/points/api/disputes/{dispute_id}/decide",
        headers=_h(csrf_pm),
        json={"decision": "reinstate"},
    )
    assert r_pm_decide.status_code == 403

    # Owner (people.approve, not cause_set_by) reinstates points
    csrf_own = login_as(client, *OWNER)
    r_reinstate = client.post(
        f"/points/api/disputes/{dispute_id}/decide",
        headers=_h(csrf_own),
        json={"decision": "reinstate", "note": "Verified brief omission"},
    )
    assert r_reinstate.status_code == 201
    assert len(r_reinstate.get_json()["reinstated_award_ids"]) == 1

    with app.app_context():
        from app.db import query_one

        aw = query_one("SELECT id, state FROM point_awards WHERE source_kind = 'deliverable' AND source_id = %s", (did,))
        assert aw["state"] in ("provisional", "confirmed")
        ev = query_one("SELECT event_type FROM point_award_events WHERE point_award_id = %s ORDER BY id DESC LIMIT 1", (aw["id"],))
        assert ev["event_type"] == "dispute_reinstated"
        cmt = query_one("SELECT body FROM chatter_messages WHERE entity_type = 'deliverable' AND entity_id = %s ORDER BY id DESC LIMIT 1", (did,))
        assert cmt is not None and "Points dispute" in cmt["body"]
