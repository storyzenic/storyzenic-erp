"""Phase 4 Exit Test: QC gate blocks transition and override records the reason."""
from __future__ import annotations

from tests.conftest import login_as


def test_qc_gate_blocks_and_override_records_reason(app, client):
    with app.app_context():
        from app.db import db_cursor, query_one
        from app.utils import utc_now

        with db_cursor(commit=True) as cur:
            cur.execute("SELECT id, client_id FROM projects LIMIT 1")
            proj = cur.fetchone()
            cur.execute("SELECT id FROM employees WHERE employee_code = 'SZ-004'")
            editor_emp_id = cur.fetchone()["id"]
            cur.execute("SELECT id FROM checklist_templates WHERE is_active = TRUE ORDER BY id LIMIT 1")
            tpl_id = cur.fetchone()["id"]
            cur.execute(
                """
                INSERT INTO deliverables (project_id, client_id, title, stage, assigned_editor_id, checklist_template_id, due_at, footage_received_at)
                VALUES (%s, %s, 'QC Gate Test Cut', 'internal_qc', %s, %s, %s, %s)
                RETURNING id
                """,
                (proj["id"], proj["client_id"], editor_emp_id, tpl_id, utc_now(), utc_now()),
            )
            d_id = int(cur.fetchone()["id"])

    # Materialize QC checklist items via GET
    csrf_ed = login_as(client, "editor@storyzenic.com", "Editor!2026")
    r_chk = client.get(f"/work/api/checklists/{d_id}")
    assert r_chk.status_code == 200
    assert r_chk.get_json()["total_count"] >= 10
    assert r_chk.get_json()["checked_count"] == 0

    # Transition internal_qc -> client_review without checking items must block with 422 qc_blocked=True
    r_blk = client.post(
        f"/production/api/deliverables/{d_id}/transition",
        json={"to_stage": "client_review"},
        headers={"X-CSRF-Token": csrf_ed},
    )
    assert r_blk.status_code == 422
    assert r_blk.get_json().get("qc_blocked") is True

    # Editor lacks production.approve, so override attempt fails 403
    r_ed_ov = client.post(
        f"/production/api/deliverables/{d_id}/transition",
        json={"to_stage": "client_review", "qc_override_reason": "Client urgently requested early preview link"},
        headers={"X-CSRF-Token": csrf_ed},
    )
    assert r_ed_ov.status_code == 403

    # PM has production.approve: short reason (<15 chars) fails 400
    csrf_pm = login_as(client, "pm@storyzenic.com", "PM!2026")
    r_short = client.post(
        f"/production/api/deliverables/{d_id}/transition",
        json={"to_stage": "client_review", "qc_override_reason": "Too short"},
        headers={"X-CSRF-Token": csrf_pm},
    )
    assert r_short.status_code == 400

    # Valid reason >= 15 chars overrides gate, moves stage, and records reason in deliverable_qc_overrides
    long_reason = "Client live-stream deadline requires early review cut without captions"
    r_ok = client.post(
        f"/production/api/deliverables/{d_id}/transition",
        json={"to_stage": "client_review", "qc_override_reason": long_reason},
        headers={"X-CSRF-Token": csrf_pm},
    )
    assert r_ok.status_code == 200, r_ok.get_json()
    assert r_ok.get_json()["deliverable"]["stage"] == "client_review"

    with app.app_context():
        from app.db import query_one

        ov = query_one("SELECT reason, array_length(unchecked_item_ids, 1) AS cnt FROM deliverable_qc_overrides WHERE deliverable_id = %s", (d_id,))
        assert ov is not None
        assert ov["reason"] == long_reason
        assert int(ov["cnt"]) >= 10
