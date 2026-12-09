"""ERP v3 Phase 1 tests: Board v3 10-status model, §3.3 transition rules, stage-status sync, quick-add, detail & tags."""
from __future__ import annotations

from datetime import timedelta

import pytest

from tests.conftest import login_as

OWNER = ("owner@storyzenic.com", "StoryZenic!2026")
PM = ("pm@storyzenic.com", "PM!2026")
EDITOR = ("editor@storyzenic.com", "Editor!2026")
ACCOUNTS = ("accounts@storyzenic.com", "Accounts!2026")


def _h(csrf: str) -> dict[str, str]:
    return {"X-CSRF-Token": csrf}


def _seed_context(app) -> dict[str, int]:
    with app.app_context():
        from app.db import query_one

        proj = query_one("SELECT id, client_id FROM projects ORDER BY id LIMIT 1")
        ed = query_one("SELECT id, user_id FROM employees WHERE employee_code = 'SZ-004'")
        pm_emp = query_one("SELECT id, user_id FROM employees WHERE employee_code = 'SZ-003'")
        return {
            "project_id": int(proj["id"]),
            "client_id": int(proj["client_id"]),
            "editor_emp_id": int(ed["id"]),
            "editor_user_id": int(ed["user_id"]),
            "pm_emp_id": int(pm_emp["id"]) if pm_emp else 0,
        }


def _make_deliverable(
    app,
    *,
    stage: str = "footage_received",
    status: str = "to_do",
    assigned_editor_id: int | None = None,
    included_revs: int = 2,
    rev_count: int = 0,
    sla_hours: int = 48,
    due_delta_hours: int = 48,
    sla_paused_at=None,
    checklist_template_id: int | None = None,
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
                     included_revisions_snapshot, revision_count, sla_hours,
                     footage_received_at, due_at, sla_paused_at, checklist_template_id)
                VALUES (%s, %s, 'Phase 1 Test Cut', %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                RETURNING id
                """,
                (
                    proj["id"],
                    proj["client_id"],
                    stage,
                    status,
                    assigned_editor_id,
                    included_revs,
                    rev_count,
                    sla_hours,
                    now - timedelta(hours=4),
                    now + timedelta(hours=due_delta_hours),
                    sla_paused_at,
                    checklist_template_id,
                ),
            )
            return int(cur.fetchone()["id"])


def test_board_status_model_flag_and_jinja_globals(app, client, monkeypatch):
    from app.board_v3 import board_status_model, is_board_v3

    monkeypatch.delenv("BOARD_STATUS_MODEL", raising=False)
    assert board_status_model() == "legacy"
    assert is_board_v3() is False

    monkeypatch.setenv("BOARD_STATUS_MODEL", "v3")
    assert board_status_model() == "v3"
    assert is_board_v3() is True

    monkeypatch.setenv("BOARD_STATUS_MODEL", "invalid")
    assert board_status_model() == "legacy"

    login_as(client, *PM)
    resp = client.get("/production")
    assert resp.status_code == 200


@pytest.mark.parametrize(
    "to_stage,expected_status",
    [
        ("rough_cut", "in_progress"),
        ("sound_color", "in_progress"),
        ("internal_qc", "in_review"),
        ("client_review", "delivered"),
        ("revisions", "in_revision"),
        ("final_delivery", "completed"),
        ("footage_received", "to_do"),
    ],
)
def test_stage_and_status_stay_in_step_while_legacy(app, client, monkeypatch, to_stage, expected_status):
    monkeypatch.setenv("BOARD_STATUS_MODEL", "legacy")
    ctx = _seed_context(app)
    d_id = _make_deliverable(app, stage="footage_received", status="to_do", assigned_editor_id=ctx["editor_emp_id"])

    with app.app_context():
        from app.blueprints.production import execute_stage_transition
        from app.db import query_one

        pm_user = query_one("SELECT id FROM users WHERE email = %s", (PM[0],))
        res, code = execute_stage_transition(d_id, to_stage, pm_user["id"], note="sync check")
        assert code == 200, res
        row = query_one("SELECT stage, status FROM deliverables WHERE id = %s", (d_id,))
        assert row["stage"] == to_stage
        assert row["status"] == expected_status

    # Also verify v3 transition syncs stage back when legacy
    csrf_pm = login_as(client, *PM)
    r_v3 = client.post(
        f"/production/api/v3/deliverables/{d_id}/transition",
        headers=_h(csrf_pm),
        json={"to_status": "in_progress", "reason": "Reopen for polish"} if expected_status == "completed" else {"to_status": "in_progress"},
    )
    assert r_v3.status_code == 200, r_v3.get_json()
    with app.app_context():
        from app.db import query_one

        row = query_one("SELECT stage, status FROM deliverables WHERE id = %s", (d_id,))
        assert row["status"] == "in_progress"
        assert row["stage"] in ("rough_cut", "sound_color")


def test_transition_rules_from_spec_3_3(app, client, monkeypatch):
    monkeypatch.setenv("BOARD_STATUS_MODEL", "v3")
    ctx = _seed_context(app)
    csrf_pm = login_as(client, *PM)

    # 1. awaiting_assets -> to_do requires valid footage link, sets footage_received_at & starts SLA
    d_await = _make_deliverable(app, stage="footage_received", status="awaiting_assets", assigned_editor_id=ctx["editor_emp_id"])
    r_no_link = client.post(f"/production/api/v3/deliverables/{d_await}/transition", headers=_h(csrf_pm), json={"to_status": "to_do"})
    assert r_no_link.status_code == 422
    assert r_no_link.get_json()["code"] == "footage_link_required"

    r_ok_link = client.post(
        f"/production/api/v3/deliverables/{d_await}/transition",
        headers=_h(csrf_pm),
        json={"to_status": "to_do", "link_url": "https://drive.google.com/drive/folders/raw-123"},
    )
    assert r_ok_link.status_code == 200, r_ok_link.get_json()
    assert r_ok_link.get_json()["deliverable"]["status"] == "to_do"

    # 2. -> in_progress requires assignee
    d_unassigned = _make_deliverable(app, status="to_do", assigned_editor_id=None)
    r_unass = client.post(f"/production/api/v3/deliverables/{d_unassigned}/transition", headers=_h(csrf_pm), json={"to_status": "in_progress"})
    assert r_unass.status_code == 422
    assert r_unass.get_json()["code"] == "assignee_required"

    # 3. in_review -> delivered: 3-pass QC gate + review link + SLA pause
    with app.app_context():
        from app.db import query_one

        tpl = query_one("SELECT id FROM checklist_templates WHERE is_active = TRUE ORDER BY id LIMIT 1")
        tpl_id = int(tpl["id"])
    d_qc = _make_deliverable(app, stage="internal_qc", status="in_review", assigned_editor_id=ctx["editor_emp_id"], checklist_template_id=tpl_id)
    r_chk = client.get(f"/work/api/checklists/{d_qc}")
    assert r_chk.status_code == 200 and r_chk.get_json()["total_count"] > 0

    r_qc_blk = client.post(f"/production/api/v3/deliverables/{d_qc}/transition", headers=_h(csrf_pm), json={"to_status": "delivered"})
    assert r_qc_blk.status_code == 422 and r_qc_blk.get_json().get("qc_blocked") is True

    # Override QC without review link still blocks for review_link_required
    r_no_rev_link = client.post(
        f"/production/api/v3/deliverables/{d_qc}/transition",
        headers=_h(csrf_pm),
        json={"to_status": "delivered", "qc_override_reason": "Client requested immediate rough preview"},
    )
    assert r_no_rev_link.status_code == 422
    assert r_no_rev_link.get_json()["code"] == "review_link_required"

    r_deliv = client.post(
        f"/production/api/v3/deliverables/{d_qc}/transition",
        headers=_h(csrf_pm),
        json={
            "to_status": "delivered",
            "qc_override_reason": "Client requested immediate rough preview",
            "link_url": "https://frame.io/presentations/review-v1",
        },
    )
    assert r_deliv.status_code == 200, r_deliv.get_json()
    assert r_deliv.get_json()["deliverable"]["sla_paused_at"] is not None

    # 4. Internal fix (in_review -> in_revision / in_progress) NEVER increments revision_count
    d_int = _make_deliverable(app, stage="internal_qc", status="in_review", assigned_editor_id=ctx["editor_emp_id"], rev_count=0)
    r_int = client.post(f"/production/api/v3/deliverables/{d_int}/transition", headers=_h(csrf_pm), json={"to_status": "in_revision"})
    assert r_int.status_code == 200
    assert r_int.get_json()["deliverable"]["revision_count"] == 0

    # 5. SLA pause extends due_at & revision count increments ONLY from delivered + overage blocks leaving in_revision
    with app.app_context():
        from app.db import db_cursor
        from app.utils import utc_now

        paused_at = utc_now() - timedelta(hours=3)
        with db_cursor(commit=True) as cur:
            cur.execute("UPDATE deliverables SET sla_paused_at = %s WHERE id = %s", (paused_at, d_qc))
        from app.db import query_one

        due_before = query_one("SELECT due_at FROM deliverables WHERE id = %s", (d_qc,))["due_at"]

    # First client revision from delivered (included_revs=1 limit test via new deliverable)
    d_ov = _make_deliverable(app, stage="client_review", status="delivered", assigned_editor_id=ctx["editor_emp_id"], included_revs=1, rev_count=1)
    with app.app_context():
        from app.db import db_cursor, query_one
        from app.utils import utc_now

        with db_cursor(commit=True) as cur:
            cur.execute("UPDATE deliverables SET sla_paused_at = %s WHERE id = %s", (utc_now() - timedelta(hours=2), d_ov))
        due_ov_before = query_one("SELECT due_at FROM deliverables WHERE id = %s", (d_ov,))["due_at"]

    r_rev = client.post(
        f"/production/api/v3/deliverables/{d_ov}/transition",
        headers=_h(csrf_pm),
        json={"to_status": "in_revision", "revision_cause": "client_change", "note": "Round 2 client feedback"},
    )
    assert r_rev.status_code == 200, r_rev.get_json()
    res_ov = r_rev.get_json()
    assert res_ov["deliverable"]["revision_count"] == 2
    assert res_ov["overage_triggered"] is True
    assert res_ov["deliverable"]["sla_paused_at"] is None
    assert res_ov["sla_paused_seconds"] >= 7000
    with app.app_context():
        from app.db import query_one

        due_ov_after = query_one("SELECT due_at FROM deliverables WHERE id = %s", (d_ov,))["due_at"]
        assert (due_ov_after - due_ov_before).total_seconds() >= 7000
        assert due_before is not None

    # Overage blocks leaving in_revision until PM approves (by a different user for dual-control)
    r_blk_ov = client.post(f"/production/api/v3/deliverables/{d_ov}/transition", headers=_h(csrf_pm), json={"to_status": "in_review"})
    assert r_blk_ov.status_code == 409
    assert r_blk_ov.get_json()["overage_blocked"] is True

    csrf_owner = login_as(client, *OWNER)
    r_app_ov = client.post(f"/production/api/deliverables/{d_ov}/approve-overage", headers=_h(csrf_owner), json={"bill_client": True})
    assert r_app_ov.status_code == 200
    r_unblk = client.post(f"/production/api/v3/deliverables/{d_ov}/transition", headers=_h(csrf_owner), json={"to_status": "in_review"})
    assert r_unblk.status_code == 200

    # 6. WIP limit full requires a note
    r_wip_set = client.post(
        "/settings/api/production",
        headers=_h(csrf_owner),
        json={"settings": {"wip_limits": {"on_hold": 1}}},
    )
    assert r_wip_set.status_code == 200
    d_hold1 = _make_deliverable(app, status="on_hold", assigned_editor_id=ctx["editor_emp_id"])
    d_hold2 = _make_deliverable(app, status="to_do", assigned_editor_id=ctx["editor_emp_id"])
    assert d_hold1 > 0
    r_wip_no_note = client.post(f"/production/api/v3/deliverables/{d_hold2}/transition", headers=_h(csrf_owner), json={"to_status": "on_hold", "reason": ""})
    assert r_wip_no_note.status_code == 400  # on_hold needs reason anyway
    # Test WIP on in_review
    client.post("/settings/api/production", headers=_h(csrf_owner), json={"settings": {"wip_limits": {"in_review": 1}}})
    d_rev_full = _make_deliverable(app, status="in_progress", assigned_editor_id=ctx["editor_emp_id"])
    r_wip_blk = client.post(f"/production/api/v3/deliverables/{d_rev_full}/transition", headers=_h(csrf_owner), json={"to_status": "in_review"})
    assert r_wip_blk.status_code == 409 and r_wip_blk.get_json()["wip_limit_exceeded"] is True
    r_wip_note = client.post(f"/production/api/v3/deliverables/{d_rev_full}/transition", headers=_h(csrf_owner), json={"to_status": "in_review", "note": "Urgent client cutoff"})
    assert r_wip_note.status_code == 200
    client.post("/settings/api/production", headers=_h(csrf_owner), json={"settings": {"wip_limits": {}}})

    # 7. -> completed generates editor pay_item for per_project profile; reopening voids pay_item (never deletes)
    with app.app_context():
        from app.db import db_cursor, query_one

        owner_uid = query_one("SELECT id FROM users WHERE email = %s", (OWNER[0],))["id"]
        with db_cursor(commit=True) as cur:
            cur.execute(
                "UPDATE pay_profiles SET status = 'superseded' WHERE employee_id = %s AND status = 'active'",
                (ctx["editor_emp_id"],),
            )
            cur.execute(
                """
                INSERT INTO pay_profiles
                    (employee_id, pay_type, base_amount, currency, per_project_basis, per_project_rate,
                     earning_trigger, effective_from, status, created_by, approved_by)
                VALUES (%s, 'per_project', 0, 'BDT', 'deliverable', 1500.00, 'final_delivery', DATE '2025-01-01', 'active', %s, %s)
                """,
                (ctx["editor_emp_id"], owner_uid, ctx["editor_user_id"]),
            )
    d_pay = _make_deliverable(app, status="delivered", assigned_editor_id=ctx["editor_emp_id"])
    r_no_final = client.post(f"/production/api/v3/deliverables/{d_pay}/transition", headers=_h(csrf_owner), json={"to_status": "completed"})
    assert r_no_final.status_code == 422 and r_no_final.get_json()["code"] == "final_link_required"

    r_comp = client.post(
        f"/production/api/v3/deliverables/{d_pay}/transition",
        headers=_h(csrf_owner),
        json={"to_status": "completed", "link_url": "https://drive.google.com/file/d/final-cut/view"},
    )
    assert r_comp.status_code == 200, r_comp.get_json()
    with app.app_context():
        from app.db import query_one

        pi = query_one("SELECT id, status, amount FROM pay_items WHERE deliverable_id = %s AND source_type = 'project'", (d_pay,))
        assert pi is not None and pi["status"] == "pending"

    # Reopening completed requires reason and voids the pay item
    r_reopen_no_reason = client.post(f"/production/api/v3/deliverables/{d_pay}/transition", headers=_h(csrf_owner), json={"to_status": "in_revision"})
    assert r_reopen_no_reason.status_code == 400
    r_reopen = client.post(
        f"/production/api/v3/deliverables/{d_pay}/transition",
        headers=_h(csrf_owner),
        json={"to_status": "in_revision", "reason": "Wrong audio track exported"},
    )
    assert r_reopen.status_code == 200, r_reopen.get_json()
    with app.app_context():
        from app.db import query_one

        pi_after = query_one("SELECT status FROM pay_items WHERE id = %s", (pi["id"],))
        assert pi_after["status"] == "voided"


def test_role_transition_rules_editor_vs_pm(app, client, monkeypatch):
    monkeypatch.setenv("BOARD_STATUS_MODEL", "v3")
    ctx = _seed_context(app)
    d_id = _make_deliverable(app, status="to_do", assigned_editor_id=ctx["editor_emp_id"])

    csrf_ed = login_as(client, *EDITOR)
    # Editor cannot jump to_do -> completed
    r_bad = client.post(
        f"/production/api/v3/deliverables/{d_id}/transition",
        headers=_h(csrf_ed),
        json={"to_status": "completed", "link_url": "https://drive.google.com/file/d/x/view"},
    )
    assert r_bad.status_code == 403

    # Editor CAN move to_do -> in_progress
    r_ok = client.post(f"/production/api/v3/deliverables/{d_id}/transition", headers=_h(csrf_ed), json={"to_status": "in_progress"})
    assert r_ok.status_code == 200

    # Editor cannot move to rejected
    r_rej = client.post(f"/production/api/v3/deliverables/{d_id}/transition", headers=_h(csrf_ed), json={"to_status": "rejected", "reason": "Cancelled"})
    assert r_rej.status_code == 403

    # PM CAN complete or reject
    csrf_pm = login_as(client, *PM)
    r_pm = client.post(
        f"/production/api/v3/deliverables/{d_id}/transition",
        headers=_h(csrf_pm),
        json={"to_status": "completed", "link_url": "https://drive.google.com/file/d/final/view"},
    )
    assert r_pm.status_code == 200


def test_quick_add_board_detail_tags_and_subtasks(app, client, monkeypatch):
    monkeypatch.setenv("BOARD_STATUS_MODEL", "v3")
    ctx = _seed_context(app)
    csrf_pm = login_as(client, *PM)

    # Quick-add creates task with task_code, default checklist & estimate
    r_qa = client.post(
        "/production/api/v3/quick-add",
        headers=_h(csrf_pm),
        json={"title": "Q4 Launch Documentary", "client_id": ctx["client_id"], "work_type_key": "short_form", "assigned_editor_id": ctx["editor_emp_id"]},
    )
    assert r_qa.status_code == 201, r_qa.get_json()
    deliv = r_qa.get_json()["deliverable"]
    did = deliv["id"]
    assert "#" in deliv["task_code"]
    assert float(deliv["estimated_hours"]) == 3.0

    # Tags add & delete
    r_tag = client.post(f"/production/api/v3/deliverables/{did}/tags", headers=_h(csrf_pm), json={"name": "Priority Launch", "color": "#EF4444"})
    assert r_tag.status_code == 201
    tag_id = r_tag.get_json()["tag"]["id"]
    assert len(r_tag.get_json()["tags"]) >= 1

    # Subtask with type & estimate; points_override gated by people.approve
    r_sub_ok = client.post(
        "/work/api/subtasks",
        headers=_h(csrf_pm),
        json={"deliverable_id": did, "title": "Custom Thumbnail", "subtask_type_key": "thumbnail", "estimate_minutes": 45},
    )
    assert r_sub_ok.status_code == 201
    sub_id = r_sub_ok.get_json()["subtask"]["id"]
    assert r_sub_ok.get_json()["subtask"]["subtask_type_key"] == "thumbnail"

    # PM lacks people.approve -> points_override 403; Owner has people.approve -> 200
    r_sub_403 = client.patch(f"/work/api/subtasks/{sub_id}", headers=_h(csrf_pm), json={"points_override": "1.5"})
    assert r_sub_403.status_code == 403
    csrf_owner = login_as(client, *OWNER)
    r_sub_200 = client.patch(f"/work/api/subtasks/{sub_id}", headers=_h(csrf_owner), json={"points_override": "1.5", "status": "done"})
    assert r_sub_200.status_code == 200
    assert float(r_sub_200.get_json()["subtask"]["points_override"]) == 1.5

    # Board v3 endpoint
    r_brd = client.get("/production/api/v3/board?work_type_key=short_form")
    assert r_brd.status_code == 200
    brd = r_brd.get_json()
    assert len(brd["statuses"]) == 10
    card = next(it for it in brd["items"] if it["id"] == did)
    assert card["task_code"] == deliv["task_code"]
    assert card["subtask_done"] == 1 and card["subtask_total"] == 1
    assert card["checklist_total"] == 6
    assert any(t["id"] == tag_id for t in card["tags"])

    # Detail endpoint
    r_det = client.get(f"/production/api/v3/deliverables/{did}/detail")
    assert r_det.status_code == 200
    det = r_det.get_json()
    assert det["deliverable"]["id"] == did
    assert len(det["checklists"]["items"]) == 6
    assert len(det["subtasks"]) == 1
    assert len(det["activity"]) >= 1

    # Remove tag
    r_del_tag = client.delete(f"/production/api/v3/deliverables/{did}/tags/{tag_id}", headers=_h(csrf_owner))
    assert r_del_tag.status_code == 200 and r_del_tag.get_json()["removed"] is True
