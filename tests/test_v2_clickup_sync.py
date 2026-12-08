"""Phase 4 Exit Test: ClickUp two-way sync HMAC 400, echo suppression, conflict policies, refused stage & taskDeleted."""
from __future__ import annotations

from datetime import timedelta
import hashlib
import hmac
import json

from app.clickup_sync import compute_sync_sha256
from tests.conftest import login_as


def _cu_sig(secret: str, raw: bytes) -> str:
    return hmac.new(secret.encode("utf-8"), raw, hashlib.sha256).hexdigest()


def test_clickup_two_way_sync_contracts(app, client):
    csrf = login_as(client, "owner@storyzenic.com", "StoryZenic!2026")

    with app.app_context():
        from app.db import db_cursor, query_one
        from app.utils import utc_now

        with db_cursor(commit=True) as cur:
            cur.execute("SELECT id, client_id FROM projects LIMIT 1")
            proj = cur.fetchone()
            cur.execute("SELECT id FROM checklist_templates WHERE is_active = TRUE ORDER BY id LIMIT 1")
            tpl_id = cur.fetchone()["id"]
            cur.execute(
                """
                INSERT INTO deliverables (project_id, client_id, title, stage, priority, checklist_template_id, due_at, footage_received_at)
                VALUES (%s, %s, 'ClickUp Linked Cut', 'internal_qc', 2, %s, '2026-12-15 18:00:00+06', %s)
                RETURNING id
                """,
                (proj["id"], proj["client_id"], tpl_id, utc_now()),
            )
            deliv_id = int(cur.fetchone()["id"])
            # Populate unchecked QC items so transition internal_qc -> client_review is blocked!
            from app.work_service import ensure_deliverable_checklist_for_round
            ensure_deliverable_checklist_for_round(cur, deliv_id, 0, tpl_id)

    # Create ClickUp list binding
    r_bind = client.post(
        "/integrations/api/clickup/bindings",
        json={
            "clickup_list_id": "cu-list-9001",
            "status_map_json": {"in qc": "internal_qc", "client review": "client_review"},
            "conflict_policy": "manual",
            "direction": "two_way",
        },
        headers={"X-CSRF-Token": csrf},
    )
    assert r_bind.status_code == 201, r_bind.get_json()
    b_id = int(r_bind.get_json()["binding"]["id"])
    secret = r_bind.get_json()["webhook_secret"]
    wh_url = f"/api/v1/webhooks/clickup/{b_id}"

    # 1. Bad X-Signature -> strictly 400 (ClickUp requirement)
    bad_raw = json.dumps({"event": "taskUpdated", "task_id": "cu-t-1", "history_items": [{"id": "h-bad"}]}).encode("utf-8")
    r_bad = client.post(wh_url, data=bad_raw, content_type="application/json", headers={"X-Signature": "0000bad"})
    assert r_bad.status_code == 400

    # Link deliverable to ClickUp task cu-t-1
    with app.app_context():
        from app.db import db_cursor, query_one
        from app.utils import utc_now

        base_fields = {
            "title": "ClickUp Linked Cut",
            "stage": "internal_qc",
            "priority": 2,
            "due_on": "2026-12-15",
            "assignee_email": "",
        }
        sha0 = compute_sync_sha256(base_fields)
        with db_cursor(commit=True) as cur:
            cur.execute(
                """
                INSERT INTO external_object_links
                    (provider, external_id, external_container_id, entity_kind, entity_id, local_synced_sha256, remote_synced_sha256, last_synced_at, sync_state)
                VALUES ('clickup', 'cu-t-1', 'cu-list-9001', 'deliverable', %s, %s, %s, %s, 'linked')
                """,
                (deliv_id, sha0, sha0, utc_now() - timedelta(minutes=10)),
            )

    # 2. Echo suppression: webhook reflects identical hash -> ignored cleanly
    echo_payload = {
        "event": "taskUpdated",
        "webhook_id": "wh-cu-1",
        "task_id": "cu-t-1",
        "history_items": [{"id": "h-echo"}],
        "task": {"id": "cu-t-1", "name": "ClickUp Linked Cut", "status": {"status": "in qc"}, "priority": {"id": "2"}},
    }
    echo_raw = json.dumps(echo_payload).encode("utf-8")
    r_echo = client.post(wh_url, data=echo_raw, content_type="application/json", headers={"X-Signature": _cu_sig(secret, echo_raw)})
    assert r_echo.status_code == 200
    assert r_echo.get_json().get("echo_suppressed") is True

    # 3. Conflict policy manual: modify local deliverable updated_at + remote name -> sync_state = 'conflict'
    with app.app_context():
        from app.db import db_cursor

        with db_cursor(commit=True) as cur:
            cur.execute("UPDATE deliverables SET title = 'Local Edited Title', updated_at = NOW() WHERE id = %s", (deliv_id,))
    conf_payload = {
        "event": "taskUpdated",
        "webhook_id": "wh-cu-1",
        "task_id": "cu-t-1",
        "history_items": [{"id": "h-conf"}],
        "task": {"id": "cu-t-1", "name": "Remote Edited Title", "status": {"status": "in qc"}, "priority": {"id": "2"}},
    }
    conf_raw = json.dumps(conf_payload).encode("utf-8")
    r_conf = client.post(wh_url, data=conf_raw, content_type="application/json", headers={"X-Signature": _cu_sig(secret, conf_raw)})
    assert r_conf.status_code == 200
    assert r_conf.get_json().get("conflict") is True

    # 4. Switch binding to clickup_wins + reset link sha to current local -> refused QC stage marks conflict
    r_patch = client.patch(
        f"/integrations/api/clickup/bindings/{b_id}",
        json={"conflict_policy": "clickup_wins"},
        headers={"X-CSRF-Token": csrf},
    )
    assert r_patch.status_code == 200
    with app.app_context():
        from app.clickup_sync import _compute_local_fields_from_deliverable
        from app.db import db_cursor

        with db_cursor(commit=True) as cur:
            _, cur_local = _compute_local_fields_from_deliverable(cur, deliv_id)
            cur_sha = compute_sync_sha256(cur_local)
            cur.execute("UPDATE external_object_links SET sync_state = 'linked', local_synced_sha256 = %s, remote_synced_sha256 = %s WHERE external_id = 'cu-t-1'", (cur_sha, cur_sha))

    stage_payload = {
        "event": "taskStatusUpdated",
        "webhook_id": "wh-cu-1",
        "task_id": "cu-t-1",
        "history_items": [{"id": "h-stage-refused"}],
        "task": {"id": "cu-t-1", "name": "Local Edited Title", "status": {"status": "client review"}, "priority": {"id": "2"}},
    }
    stage_raw = json.dumps(stage_payload).encode("utf-8")
    r_stg = client.post(wh_url, data=stage_raw, content_type="application/json", headers={"X-Signature": _cu_sig(secret, stage_raw)})
    assert r_stg.status_code == 200
    assert r_stg.get_json().get("conflict") is True

    # 5. taskDeleted unlinks without deleting ERP deliverable
    del_payload = {"event": "taskDeleted", "webhook_id": "wh-cu-1", "task_id": "cu-t-1", "history_items": [{"id": "h-del"}]}
    del_raw = json.dumps(del_payload).encode("utf-8")
    r_del = client.post(wh_url, data=del_raw, content_type="application/json", headers={"X-Signature": _cu_sig(secret, del_raw)})
    assert r_del.status_code == 200
    assert r_del.get_json().get("unlinked") is True
    with app.app_context():
        from app.db import query_one

        assert query_one("SELECT id, stage FROM deliverables WHERE id = %s", (deliv_id,)) is not None
        assert query_one("SELECT sync_state FROM external_object_links WHERE external_id = 'cu-t-1'")["sync_state"] == "unlinked"
